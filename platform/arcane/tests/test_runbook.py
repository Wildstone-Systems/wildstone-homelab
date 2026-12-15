"""Executable and negative contracts for Arcane operations."""

from __future__ import annotations

import re
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
README = ROOT / "platform" / "arcane" / "README.md"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from catalog.render import canonical_project_digest

HOST_ID = "host_0123456789abcdef0123456789abcdef"
IMAGE = "docker.io/library/busybox@sha256:" + "1" * 64


def read_runbook() -> str:
    return README.read_text(encoding="utf-8")


def shell_blocks(text: str) -> str:
    blocks = "\n".join(re.findall(r"```(?:bash|sh)\n(.*?)```", text, re.DOTALL))
    return re.sub(r"\\\n\s*", "", blocks)


def write_custom_project(project: Path, name: str, service_id: str) -> str:
    project.mkdir(parents=True, exist_ok=True)
    compose = f"services:\n  app:\n    image: {IMAGE}\n"
    rendered = {"services": {"app": {"image": IMAGE}}}
    (project / "compose.yaml").write_text(compose, encoding="utf-8")
    (project / "compose.rendered.json").write_text(
        json.dumps(rendered, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    desired = canonical_project_digest([
        ("compose.rendered.json", False, (project / "compose.rendered.json").read_bytes()),
        ("compose.yaml", False, (project / "compose.yaml").read_bytes()),
    ])
    metadata = {
        "schema_version": 1,
        "service_id": service_id,
        "project_name": name,
        "designated_host": HOST_ID,
        "desired_configuration_sha256": desired,
        "catalog": None,
        "routes": [],
        "required_mounts": [],
        "persistent_storage": [],
        "secret_references": [],
        "health_checks": [],
        "recovery": {
            "prerequisites": ["configuration", "secret-custody", "application-data"],
            "restore_order": [],
            "single_writer": True,
        },
        "backup": {
            "consistency": "stop",
            "encryption": "required",
            "retention": "operator-policy",
            "artifacts": [],
        },
        "evidence": {
            "service_id": service_id,
            "configuration_commit": "0" * 40,
            "latest_restore_evidence": None,
        },
    }
    (project / "project.metadata.json").write_text(
        json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return desired


def write_ownership_inputs(repo: Path, assignments: list[str]) -> tuple[Path, Path]:
    catalog = repo / "catalog/bundled/catalog-v1.json"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_text(json.dumps({
        "schema_version": 1,
        "catalog_id": "test-catalog",
        "catalog_version": "1",
        "projects": [],
    }), encoding="utf-8")
    known_hosts = repo / "platform/arcane/known-hosts.json"
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    known_hosts.write_text(json.dumps({
        "schema_version": 1,
        "hosts": {HOST_ID: assignments},
    }), encoding="utf-8")
    return catalog, known_hosts


class ArcaneRunbookContracts(unittest.TestCase):
    def test_root_session_and_private_layout_are_exact(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        self.assertLess(commands.index("sudo -i\ncd /srv/wildstone"), commands.index("docker compose"))
        for path in (
            "/srv/wildstone/platform/arcane/data",
            "/srv/wildstone/config/projects",
            "/srv/wildstone/config/platform/arcane",
            "/run/wildstone/secrets",
        ):
            self.assertIn(f"install -d -o root -g root -m 0700 {path}", commands)
        self.assertNotRegex(commands, r"(?im)\brm\s+-rf\b")

    def test_secret_custody_and_first_admin_lifecycle_are_private(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        common = (
            "python3 -m bootstrap.secret_custody --repo /srv/wildstone/config "
            "--identity /var/lib/wildstone/custody/age.key "
            "--runtime /run/wildstone/secrets "
        )
        self.assertIn(common + "seal arcane", commands)
        self.assertIn(common + "verify", commands)
        self.assertIn(common + "project arcane", commands)
        self.assertIn('"arcane/encryption-key"', commands)
        self.assertIn('"arcane/initial-admin-password"', commands)
        for path in (
            "/run/wildstone/secrets/current/arcane/encryption-key",
            "/run/wildstone/secrets/current/arcane/initial-admin-password",
        ):
            self.assertIn(path, text)
        self.assertIn("root:root 600", text)
        self.assertRegex(text, r"(?is)wildstone-operator.{0,240}(?:separate|independent).{0,160}(?:Owner|LLDAP)")
        self.assertRegex(text, r"(?is)initial-admin-password.{0,500}(?:first|bootstrap)")
        self.assertRegex(text, r"(?is)future empty-state.{0,300}(?:bootstrap|recovery)")
        self.assertRegex(text, r"(?is)encryption key.{0,180}(?:stable|retain|custody)")
        self.assertNotRegex(commands, r"(?im)^\s*(?:export\s+)?[A-Z0-9_]*(?:PASSWORD|SECRET|KEY)[A-Z0-9_]*=")

    def test_first_login_retrieval_is_exact_private_and_securely_removed(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        path = "/run/wildstone/arcane-first-login/initial-admin-password"
        self.assertIn("install -d -o root -g root -m 0700 /run/wildstone/arcane-first-login", commands)
        self.assertIn(f"docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml cp arcane:/app/data/initial-admin-password {path}", commands)
        self.assertIn(f"chown root:root {path}", commands)
        self.assertIn(f"chmod 0600 {path}", commands)
        self.assertIn(f"cat {path}", commands)
        self.assertIn(f"truncate -s 0 {path}", commands)
        self.assertIn(f"rm -f {path}", commands)
        self.assertRegex(text, r"(?is)private terminal.{0,300}change.{0,120}password.{0,200}(?:sign out|log out).{0,120}(?:sign in|login)")
        self.assertRegex(text, r"(?is)(?:never|do not).{0,120}(?:chat|log|argv|environment)")

    def test_encryption_key_rotation_fails_closed_without_supported_migration(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        self.assertIn("https://github.com/getarcaneapp/arcane/releases/tag/v3.2.1", text)
        self.assertIn("https://getarcane.app/docs/get-started/installation", text)
        self.assertRegex(text, r"(?is)v3\.2\.1.{0,500}no supported in-place.{0,100}migration")
        self.assertRegex(text, r"(?is)do not.{0,120}(?:seal|project|replace).{0,160}encryption key")
        self.assertRegex(text, r"(?is)abort.{0,300}backup.{0,300}(?:retain|preserve).{0,120}old key.{0,300}escalat")
        self.assertNotIn("follow the upstream migration procedure", text.lower())
        self.assertNotRegex(commands, r"(?im)^.*(?:rotate|migrate).*(?:encryption-key|encryption key).*$")

    def test_image_update_and_rollback_are_digest_only_and_complete(self) -> None:
        text = read_runbook()
        script = re.search(r"```bash\n# arcane-image-update-script\n(.*?)```", text, re.DOTALL)
        self.assertIsNotNone(script)
        body = re.sub(r"\\\n\s*", "", script.group(1))
        for value in (
            "prior_ref=",
            "read -r candidate_digest",
            "linux/amd64",
            "docker image pull --platform linux/amd64",
            "docker image inspect --format '{{.Os}}/{{.Architecture}}'",
            "python3 tools/architecture/check_compose.py",
            "python3 tools/architecture/check_boundaries.py",
            "config",
            "pull arcane",
            "up -d --force-recreate --wait --wait-timeout 180 arcane",
            "docker inspect --format '{{.State.Health.Status}}'",
            "ownership.py status",
            "rollback_image",
            "prior_ref",
        ):
            self.assertIn(value, body)
        self.assertRegex(body, r"sha256:\[0-9a-f\]\{64\}")
        self.assertNotRegex(body, r"ghcr\.io/getarcaneapp/manager:(?:latest|next|v\d+(?:\.\d+){0,2})(?:[\s\"']|$)")
        self.assertRegex(text, r"(?is)verify.{0,300}(?:login|sign in).{0,300}(?:state|database).{0,300}projects?")
        self.assertRegex(text, r"(?is)failed verification.{0,200}(?:restore|rollback).{0,160}prior exact\s+digest")

    def test_image_reference_logic_executes_against_actual_compose_shape(self) -> None:
        text = read_runbook()
        script = re.search(r"```bash\n# arcane-image-update-script\n(.*?)```", text, re.DOTALL).group(1)
        extract = re.search(r'prior_ref="\$\(python3 - "\$compose_file" "\$lock_file" <<\'PY\'\n(.*?)\nPY\n\)"', script, re.DOTALL).group(1)
        original = (ROOT / "platform" / "arcane" / "compose.yaml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            compose = Path(directory) / "compose.yaml"; compose.write_text(original)
            lock = Path(directory) / "image.lock"; lock.write_text(re.search(r"(?m)^\s*image:\s*(\S+)\s*$", original).group(1) + "\n")
            journal = Path(directory) / ".journal"
            captured = subprocess.run(["python3", "-c", extract, str(compose), str(lock)], text=True, capture_output=True, check=True).stdout.strip()
            replacement = "ghcr.io/getarcaneapp/manager:v3.2.1@sha256:" + "a" * 64
            subprocess.run(["python3", str(ROOT / "platform/arcane/pin_transaction.py"), "transition", "--compose", str(compose), "--lock", str(lock), "--journal", str(journal), "--prior", captured, "--candidate", replacement, "--target", "candidate"], check=True)
            changed = compose.read_text()
        changed_indexes = [index for index, pair in enumerate(zip(original.splitlines(), changed.splitlines())) if pair[0] != pair[1]]
        self.assertEqual([10], changed_indexes)
        self.assertIn(f"image: {replacement}", changed.splitlines()[10])

    def test_image_pin_contract_updates_compose_and_lock_together(self) -> None:
        lock = ROOT / "platform" / "arcane" / "image.lock"
        old = lock.read_text(encoding="utf-8").strip()
        self.assertEqual(old, re.search(r"(?m)^\s*image:\s*(\S+)\s*$", (ROOT / "platform" / "arcane" / "compose.yaml").read_text()).group(1))
        script = re.search(r"```bash\n# arcane-image-update-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        candidate = "ghcr.io/getarcaneapp/manager:v3.2.1@sha256:" + "b" * 64
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); compose = root / "compose.yaml"; candidate_lock = root / "image.lock"; journal = root / ".journal"
            compose.write_text((ROOT / "platform" / "arcane" / "compose.yaml").read_text()); candidate_lock.write_text(old + "\n")
            subprocess.run(["python3", str(ROOT / "platform/arcane/pin_transaction.py"), "transition", "--compose", str(compose), "--lock", str(candidate_lock), "--journal", str(journal), "--prior", old, "--candidate", candidate, "--target", "candidate"], check=True)
            self.assertEqual(candidate, candidate_lock.read_text().strip())
            self.assertEqual(candidate, re.search(r"(?m)^\s*image:\s*(\S+)\s*$", compose.read_text()).group(1))
            self.assertNotIn(old, compose.read_text() + candidate_lock.read_text())
        for path in (ROOT / "platform" / "arcane" / "tests").glob("*.py"):
            self.assertNotIn(old.rsplit("@", 1)[1], path.read_text(encoding="utf-8"))
        for command in ("python3 -m unittest discover -s platform/arcane/tests -p 'test_*.py' -v", "python3 tools/architecture/check_compose.py", "python3 tools/architecture/check_boundaries.py", "python3 platform/arcane/tests/real_arcane_smoke.py", 'git add -- "$compose_file" "$lock_file"', 'git commit -m "ops(arcane): update reviewed image pin"'):
            self.assertIn(command, script)

    def test_image_pin_journal_recovery_precedes_reference_extraction(self) -> None:
        script = re.search(r"```bash\n# arcane-image-update-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        recover = 'python3 platform/arcane/pin_transaction.py recover --compose "$compose_file" --lock "$lock_file" --journal "$journal_file"'
        update = 'python3 platform/arcane/pin_transaction.py transition --compose "$compose_file" --lock "$lock_file" --journal "$journal_file" --prior "$1" --candidate "$2" --target candidate'
        rollback = 'python3 platform/arcane/pin_transaction.py transition --compose "$compose_file" --lock "$lock_file" --journal "$journal_file" --prior "$prior_ref" --candidate "$candidate_ref" --target prior'
        self.assertIn(recover, script)
        self.assertLess(script.index(recover), script.index('prior_ref="$(python3'))
        self.assertIn(update, script)
        self.assertIn(rollback, script)

    def test_image_update_lock_covers_recovery_through_commit_or_rollback(self) -> None:
        script = re.search(r"```bash\n# arcane-image-update-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        lock = 'exec 9>/run/lock/wildstone-arcane-image-update.lock\nflock -n 9 || { echo \'refuse: Arcane image update already in progress\' >&2; exit 73; }'
        self.assertIn(lock, script)
        self.assertLess(script.index(lock), script.index("pin_transaction.py recover"))
        self.assertIn("release_image_lock", script)
        for function in ("commit_candidate", "rollback_image"):
            body = re.search(function + r"\(\) \{(.*?)\n\}", script, re.DOTALL).group(1)
            self.assertIn("release_image_lock", body)

    def test_validate_route_then_pull_start_health_and_bounded_logs(self) -> None:
        commands = shell_blocks(read_runbook())
        compose = (
            "docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env "
            "-f platform/arcane/compose.yaml "
        )
        ordered = (
            compose + "config",
            "python3 platform/caddy/routes.py validate --routes platform/arcane/routes.fixture.json",
            compose + "pull",
            compose + "up -d --wait --wait-timeout 180",
            "python3 platform/caddy/routes.py check-aliases --routes platform/arcane/routes.fixture.json --network wildstone-routing",
            compose + "ps",
        )
        positions = [commands.index(value) for value in ordered]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(compose + "logs --since 10m --tail 200 arcane", commands)
        self.assertIn("docker network inspect wildstone-routing", commands)






    def test_adoption_metadata_state_transition_is_clean_only_after_joint_commit(self) -> None:
        ownership = ROOT / "platform" / "arcane" / "ownership.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            project = repo / "projects" / "adopted"
            write_custom_project(project, "adopted", "svc_11111111111111111111111111111111")
            catalog, known_hosts = write_ownership_inputs(repo, ["adopted"])
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            staged = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--name-only"], text=True, capture_output=True, check=True).stdout.splitlines()
            self.assertIn("projects/adopted/project.metadata.json", staged)
            self.assertIn("projects/adopted/compose.yaml", staged)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt custom project"], check=True)
            after = subprocess.run([
                "python3", str(ownership), "status", "--repo", str(repo),
                "--catalog", str(catalog), "--known-hosts", str(known_hosts),
                "--host-id", HOST_ID,
            ], capture_output=True)
            self.assertEqual(0, after.returncode, after.stderr.decode())
            record = json.loads(after.stdout)["projects"][0]
            self.assertEqual("custom-project", record["ownership"])
            self.assertEqual("custom", record["state"])




    def test_publisher_has_no_manager_application_deploy_or_data_authority(self) -> None:
        source = (ROOT / "catalog" / "publication.py").read_text(encoding="utf-8")
        for forbidden in (
            "docker compose up", "docker compose down", "docker compose stop",
            "docker compose start", "/srv/wildstone/apps/", "deploy", "reconcile",
        ):
            self.assertNotIn(forbidden, source)




    def test_relative_bind_preflight_exits_before_stop_or_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            source = root / "local" / "demo"
            destination = repo / "projects" / "managed" / "demo"
            source.mkdir(parents=True)
            repo.mkdir()
            compose = source / "compose.yaml"
            compose.write_text("services:\n  app:\n    image: busybox:latest\n    volumes:\n      - ./data:/data\n", encoding="utf-8")
            original = compose.read_bytes()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "bind-guard@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Bind Guard"], check=True)
            (repo / "sentinel").write_text("unchanged\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fixture"], check=True)
            manager_stop = root / "manager-stop"
            app_stop = root / "app-stop"
            baseline = root / "private" / "binds.json"
            runner = root / "preflight.sh"
            runner.write_text(
                "set -Eeuo pipefail\n"
                f"python3 {ROOT / 'platform/arcane/compose_bind_guard.py'} preflight --compose {compose} --source-project-directory {source} --destination-project-directory {destination} --baseline {baseline}\n"
                f": > {manager_stop}\n: > {app_stop}\nmkdir -p {destination}\n",
                encoding="utf-8",
            )
            result = subprocess.run(["bash", str(runner)], capture_output=True, text=True, check=False, timeout=30)
            self.assertNotEqual(0, result.returncode)
            self.assertFalse(manager_stop.exists())
            self.assertFalse(app_stop.exists())
            self.assertFalse(destination.exists())
            self.assertFalse(baseline.exists())
            self.assertEqual(original, compose.read_bytes())
            status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain=v1"], capture_output=True, text=True, check=True).stdout
            self.assertEqual("", status)








    def test_current_password_rotation_client_executes_without_secret_output(self) -> None:
        text = read_runbook()
        match = re.search(r"```python\n# arcane-current-password-rotation\n(.*?)```", text, re.DOTALL)
        self.assertIsNotNone(match)
        source = match.group(1)
        compile(source, "runbook-password-rotation", "exec")
        state = {"password": "old-value", "sessions": set(), "denial_status": 401, "denial_body": {"title": "Unauthorized", "status": 401, "detail": "Invalid username or password"}}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.loads(raw)
                if self.path == "/api/auth/login":
                    if body.get("password") != state["password"]:
                        encoded = json.dumps(state["denial_body"]).encode()
                        self.send_response(state["denial_status"]); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(encoded); return
                    state["sessions"].add("session=ok")
                    self.send_response(200); self.send_header("Set-Cookie", "session=ok; HttpOnly; SameSite=Strict"); self.end_headers(); self.wfile.write(b'{"data":{}}'); return
                if self.path == "/api/auth/password" and self.headers.get("Cookie") in state["sessions"]:
                    if set(body) != {"currentPassword", "newPassword"} or body["currentPassword"] != state["password"]:
                        self.send_response(400); self.end_headers(); return
                    state["password"] = body["newPassword"]
                    self.send_response(200); self.end_headers(); self.wfile.write(b'{}'); return
                self.send_response(404); self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            namespace = {"__name__": "runbook_test"}
            exec(compile(source, "runbook-password-rotation", "exec"), namespace)
            secrets = iter(("old-value", "new-value", "new-value"))
            output = []
            namespace["main"](get_secret=lambda _prompt: next(secrets), base=f"http://127.0.0.1:{server.server_port}", emit=output.append)
            self.assertEqual("new-value", state["password"])
            self.assertEqual(["Arcane current password rotation verified: committed"], output)
            self.assertNotIn("old-value", "".join(output)); self.assertNotIn("new-value", "".join(output))
            state["denial_status"] = 401
            state["denial_body"] = {"title": "Unauthorized", "status": 401, "detail": "Invalid username or password"}
            namespace["_login"](f"http://127.0.0.1:{server.server_port}", "wrong", must_succeed=False)
            for false_status in (400, 403, 429, 500):
                state["denial_status"] = false_status
                state["denial_body"] = {"title": "Other", "status": false_status, "detail": "not the credential proof"}
                with self.assertRaises(RuntimeError):
                    namespace["_login"](f"http://127.0.0.1:{server.server_port}", "wrong", must_succeed=False)
            state["denial_status"] = 401
            state["denial_body"] = {"title": "Unauthorized", "status": 401, "detail": "different reason"}
            with self.assertRaises(RuntimeError):
                namespace["_login"](f"http://127.0.0.1:{server.server_port}", "wrong", must_succeed=False)
        finally:
            server.shutdown(); server.server_close(); thread.join()
        self.assertNotRegex(source, r"os\.environ|sys\.argv|(?<!\.)\bopen\(")

    def test_password_rotation_classifies_dropped_mutation_outcomes_with_fresh_logins(self) -> None:
        source = re.search(r"```python\n# arcane-current-password-rotation\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        state = {"accepted": {"old-value"}, "sessions": set(), "mode": "commit-drop", "login_attempts": []}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args): pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                if self.path == "/api/auth/login":
                    password = body.get("password"); state["login_attempts"].append(password)
                    if password not in state["accepted"]:
                        encoded = b'{"title":"Unauthorized","status":401,"detail":"Invalid username or password"}'
                        self.send_response(401); self.end_headers(); self.wfile.write(encoded); return
                    state["sessions"].add("session=ok")
                    self.send_response(200); self.send_header("Set-Cookie", "session=ok; HttpOnly"); self.end_headers(); self.wfile.write(b'{"data":{}}'); return
                if self.path == "/api/auth/password":
                    mode = state["mode"]
                    if mode == "commit-drop": state["accepted"] = {"new-value"}
                    elif mode == "both-drop": state["accepted"] = {"old-value", "new-value"}
                    elif mode == "neither-drop": state["accepted"] = set()
                    self.connection.shutdown(socket.SHUT_RDWR); self.connection.close(); return
                self.send_response(404); self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            namespace = {"__name__": "runbook_test"}; exec(compile(source, "runbook-password-rotation", "exec"), namespace)
            base = f"http://127.0.0.1:{server.server_port}"
            for mode, expected in (("commit-drop", "committed"), ("prior-drop", "not committed"), ("both-drop", "manual recovery"), ("neither-drop", "manual recovery")):
                with self.subTest(mode=mode):
                    state.update(accepted={"old-value"}, sessions=set(), mode=mode, login_attempts=[])
                    output = []; secrets = iter(("old-value", "new-value", "new-value"))
                    if expected == "committed":
                        namespace["main"](get_secret=lambda _prompt: next(secrets), base=base, emit=output.append)
                        self.assertEqual(["Arcane current password rotation verified: committed"], output)
                    else:
                        with self.assertRaisesRegex(RuntimeError, expected):
                            namespace["main"](get_secret=lambda _prompt: next(secrets), base=base, emit=output.append)
                    self.assertEqual(["old-value", "new-value", "old-value"], state["login_attempts"])
                    self.assertNotIn("old-value", "".join(output)); self.assertNotIn("new-value", "".join(output))
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_backup_restore_blocks_are_strict_complete_and_cleanup_plaintext(self) -> None:
        text = read_runbook()
        for marker in ("arcane-backup-script", "arcane-staged-restore-script"):
            block = re.search(r"```bash\n# " + marker + r"\n(.*?)```", text, re.DOTALL)
            self.assertIsNotNone(block)
            body = block.group(1)
            self.assertTrue(body.startswith("set -Eeuo pipefail\n"))
            subprocess.run(["bash", "-n"], input=body, text=True, check=True)
        self.assertIn("source-manifest.json", text)
        self.assertIn("archive-manifest.json", text)
        self.assertIn("cmp /run/wildstone/arcane-backup/source-manifest.json /run/wildstone/arcane-backup/archive-manifest.json", text)
        self.assertRegex(text, r"(?s)trap .*restore_cleanup.*EXIT.*?/run/wildstone/staged-secrets")
        self.assertIn("live_before.stat", text); self.assertIn("live_after.stat", text)
        self.assertIn("cmp /run/wildstone/arcane-restore-proof/live_before.stat /run/wildstone/arcane-restore-proof/live_after.stat", text)

    def test_backup_manifest_verifier_executes_and_detects_complete_archive(self) -> None:
        text = read_runbook()
        source_code = re.search(r"# arcane-source-manifest\n(.*?)\nPY", text, re.DOTALL).group(1)
        archive_code = re.search(r"# arcane-archive-manifest\n(.*?)\nPY", text, re.DOTALL).group(1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            (data / "nested").mkdir(parents=True)
            (data / "database.bin").write_bytes(b"database-state")
            (data / "nested" / "config.json").write_text('{"ok":true}\n')
            (data / "link").symlink_to("database.bin")
            source_manifest = root / "source.json"
            archive_manifest = root / "archive.json"
            subprocess.run(["python3", "-c", source_code, str(data), str(source_manifest)], check=True)
            tar_process = subprocess.Popen(
                ["tar", "--create", "--numeric-owner", "--directory", str(root), "data"],
                stdout=subprocess.PIPE,
            )
            verified = subprocess.run(
                ["python3", "-c", archive_code, str(archive_manifest)],
                stdin=tar_process.stdout,
                capture_output=True,
            )
            tar_process.stdout.close()
            tar_return = tar_process.wait()
            self.assertEqual(0, tar_return)
            self.assertEqual(0, verified.returncode, verified.stderr.decode())
            self.assertEqual(source_manifest.read_bytes(), archive_manifest.read_bytes())

    def test_backup_restore_and_break_glass_preserve_data(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        for value in (
            "/srv/wildstone/platform/arcane/data",
            "/media/offline/arcane-state.tar.age",
            "/media/offline/configuration.bundle",
            "/media/offline/deployment-identity.age",
            "/var/lib/wildstone/custody/age.key",
            "/srv/wildstone-recovery/arcane-data",
        ):
            self.assertIn(value, text)
        self.assertRegex(text, r"(?is)(?:exclude|never include).{0,180}/run/wildstone/secrets")
        self.assertRegex(text, r"(?is)(?:exclude|never include).{0,180}/var/run/docker.sock")
        self.assertRegex(text, r"(?is)absent or empty.{0,180}(?:staged|destination)")
        self.assertRegex(text, r"(?is)stop here.{0,260}(?:promotion|live)")
        self.assertIn("ssh operator@arcane-host.home.arpa\nsudo -i\ncd /srv/wildstone", commands)
        compose = (
            "docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env "
            "-f platform/arcane/compose.yaml "
        )
        for suffix in ("ps", "stop arcane", "up -d arcane", "up -d --force-recreate arcane"):
            self.assertIn(compose + suffix, commands)
        self.assertRegex(text, r"(?is)Arcane.{0,200}(?:unavailable|stopped).{0,240}(?:application|stack).{0,100}(?:remain|continue)")
        self.assertIn("age --decrypt --identity /media/offline/recovery.key /media/offline/arcane-state.tar.age | tar --list --file -", commands)
        self.assertIn("git bundle verify /media/offline/configuration.bundle", commands)
        self.assertIn("stat -c '%u:%g %a %n' /srv/wildstone-recovery/arcane-data", commands)
        self.assertIn("project arcane", commands)
        self.assertIn("live_before.sha256", commands)
        self.assertIn("live_after.sha256", commands)
        self.assertIn("cmp /run/wildstone/arcane-restore-proof/live_before.sha256 /run/wildstone/arcane-restore-proof/live_after.sha256", commands)
        self.assertRegex(text, r"(?is)(?:offline|isolated).{0,300}(?:login|sign in).{0,200}(?:feasible|loopback|temporary)")


    def test_no_destructive_or_live_deployment_commands(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        forbidden = (
            r"(?im)docker compose[^\n]*\bdown\b",
            r"(?im)\bdown\s+-v\b|\bvolume\s+(?:rm|prune)\b",
            r"(?im)\bdocker\s+(?:system|container|image|network)\s+prune\b",
            r"(?im)\brm\s+-rf\b",
            r"(?im)\bports:\b|3552:3552",
        )
        for pattern in forbidden:
            self.assertNotRegex(commands, pattern)
        self.assertRegex(text, r"(?is)(?:does not|do not|not).{0,120}(?:authorize|perform).{0,80}live deployment")


class UnifiedCatalogCustodyDocumentationContracts(unittest.TestCase):
    """Task 10 operator contracts shared by catalog, Arcane, and recovery."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = (ROOT / "catalog" / "README.md").read_text(encoding="utf-8")
        cls.arcane = read_runbook()
        cls.architecture = (ROOT / "docs" / "architecture" / "README.md").read_text(encoding="utf-8")
        cls.design = (ROOT / "docs" / "design" / "compose-first-product-and-installer-contract.md").read_text(encoding="utf-8")
        cls.recovery = (ROOT / "recovery" / "README.md").read_text(encoding="utf-8")
        cls.docs = "\n".join((cls.catalog, cls.arcane, cls.architecture, cls.design, cls.recovery))
        cls.catalog_flat = " ".join(cls.catalog.split())
        cls.recovery_flat = " ".join(cls.recovery.split())
        cls.docs_flat = " ".join(cls.docs.split())

    def test_authoritative_docs_exclude_transitional_ownership_terms(self) -> None:
        authoritative = {
            "catalog": self.catalog,
            "arcane": self.arcane,
            "architecture": self.architecture,
            "design": self.design,
            "recovery": self.recovery,
        }
        forbidden = (
            r"(?i)(?<![\w-])wildstone-managed(?![\w-])",
            r"(?i)(?<![\w-])arcane-local(?![\w-])",
            r"(?i)(?<![\w/])projects/managed(?![\w/])",
        )
        for name, text in authoritative.items():
            for pattern in forbidden:
                with self.subTest(document=name, pattern=pattern):
                    self.assertIsNone(re.search(pattern, text))

    def test_one_canonical_project_path_and_closed_state_vocabulary(self) -> None:
        self.assertIn("/srv/wildstone/config/projects/<project>", self.catalog)
        for obsolete in ("/srv/wildstone/config/projects/managed", "/srv/wildstone/platform/arcane/projects"):
            self.assertNotIn(obsolete, self.docs)
        self.assertIn("`managed`, `modified`, `custom`, `dirty`, and `pending`", self.catalog_flat)
        self.assertRegex(self.catalog_flat, r"(?is)invalid.{0,240}precedence.{0,240}fail(?:s)? closed")
        self.assertRegex(self.catalog_flat, r"(?is)publish.{0,80}adopt.{0,80}reset.{0,160}actions.{0,100}not states")

    def test_arcane_authority_and_explicit_operator_choices_are_bounded(self) -> None:
        for phrase in (
            "host-root-equivalent", "no `.git`", "Git credential",
            "private key", "repository write bind",
            "direct declared bind authority only", "read-only",
            "Keep", "bounded private diff evidence", "publish or adopt",
            "deliberate reset", "No inferred adoption",
        ):
            self.assertIn(phrase.lower(), self.catalog.lower())
        self.assertRegex(self.catalog, r"(?is)Arcane writer fence.{0,240}stopped.{0,240}commit read-back")

    def test_arcane_authority_language_does_not_claim_socket_containment(self) -> None:
        authoritative = {
            "catalog": self.catalog,
            "arcane": self.arcane,
            "architecture": self.architecture,
            "design": self.design,
            "recovery": self.recovery,
        }
        for name, text in authoritative.items():
            flat = " ".join(text.split())
            with self.subTest(document=name):
                self.assertRegex(flat, r"(?is)direct declared bind authority only")
                self.assertRegex(flat, r"(?is)rootful Docker socket.{0,180}not a containment or security boundary|not a containment or security boundary.{0,180}rootful Docker")
                self.assertRegex(flat, r"(?is)read-only.{0,180}(?:project|canonical)|(?:project|canonical).{0,180}read-only")
        self.assertRegex(
            self.catalog_flat,
            r"(?is)inspect or restart applications.{0,160}must not edit reviewed Git intent",
        )
        for phrase in (
            "direct declared bind authority only",
            "not a containment or security boundary",
            "mount, read, or write any host path",
            "operator trust",
        ):
            self.assertIn(phrase, self.docs_flat.lower())
        for false_claim in (
            "Arcane may edit a mounted canonical project definition",
            "Arcane remains a full Docker administrator and may edit a canonical project",
        ):
            self.assertNotIn(false_claim, self.docs)
        self.assertRegex(
            self.docs_flat,
            r"(?is)stop(?:ping)? Arcane.{0,180}verif(?:y|ying|ied).{0,80}stopped.{0,220}(?:custody|reset|recovery)",
        )
        self.assertRegex(
            self.docs_flat,
            r"(?is)SSH.{0,120}direct Compose.{0,180}independent",
        )

    def test_current_cli_inputs_lock_custody_and_publication_boundary_are_exact(self) -> None:
        commands = shell_blocks(self.catalog)
        publish = re.search(r"python3 -m catalog publish.*?(?=\n\S|\Z)", commands, re.DOTALL)
        self.assertIsNotNone(publish)
        for option in (
            "--repo", "--catalog", "--known-hosts", "--host", "--project",
            "--private-root", "--source", "--allowlist", "--service-id",
            "--catalog-source-root", "--action",
        ):
            self.assertIn(option, publish.group(0))
        self.assertNotIn("catalog.publication prepare", commands)
        for phrase in (
            "one root-owned transaction lock", "private transaction root",
            "private quarantine", "private source custody", "exact commit read-back",
            "prepared", "candidate-verified", "publication-started", "files-published",
            "index-verified", "commit-attempted", "commit-verified",
            "classification-verified",
        ):
            self.assertIn(phrase, self.catalog_flat.lower())
        self.assertRegex(self.catalog_flat, r"(?is)unknown or unassigned host.{0,120}fails closed")
        self.assertRegex(self.catalog_flat, r"(?is)publication never.{0,160}(?:deploys|restarts) containers.{0,160}application data")

    def test_readme_command_examples_match_closed_help_option_sets(self) -> None:
        from catalog import __main__ as cli

        expected = {
            "prepare-source": cli._PREPARE_SOURCE,
            "prepare": cli._PREPARE,
            "publish": cli._PREPARE,
            "reset-prepare": cli._RESET_BASE | cli._CATALOG_TUPLE,
            "reset": cli._RESET_BASE | cli._CATALOG_TUPLE | cli._RESET_REVIEW,
            "recover": cli._RECOVER,
            "status": cli._COMMON,
        }
        observed: dict[str, list[set[str]]] = {name: [] for name in expected}
        for raw_block in re.findall(r"```bash\n(.*?)```", self.catalog, re.DOTALL):
            logical = re.sub(r"\\\n\s*", " ", raw_block)
            for match in re.finditer(
                r"python3 -m catalog (prepare-source|prepare|publish|reset-prepare|reset|recover|status)\b([^\n]*)",
                logical,
            ):
                observed[match.group(1)].append(set(re.findall(r"--[a-z0-9-]+", match.group(2))))
        for command, options in expected.items():
            with self.subTest(command=command):
                self.assertIn(options, observed[command])

    def test_recovery_and_git_payload_boundaries_are_explicit(self) -> None:
        for phrase in (
            "application data", "databases", "logs", "volumes", "sockets",
            "raw backup payloads", "runtime plaintext", "identifiers, digests, and status only",
            "independent age custody", "configuration recovery", "application-data recovery",
        ):
            self.assertIn(phrase.lower(), self.recovery_flat.lower())
        for phrase in (
            "precommit", "restore", "quarantine", "preserve the source",
            "no application mutation", "postcommit", "finish classification",
            "preserve the old source", "separate deployment approval",
            "ambiguous", "preserve the journal", "all bytes", "Arcane stopped",
            "do not delete, move, or retry", "stable inspection",
        ):
            self.assertIn(phrase.lower(), self.recovery_flat.lower())

    def test_custom_candidate_authoring_uses_private_transient_source_and_writer_fence(self) -> None:
        block = re.search(
            r"```bash\n# catalog-source-custody-setup\n(.*?)```",
            self.catalog, re.DOTALL,
        )
        self.assertIsNotNone(block)
        script = block.group(1)
        for command in (
            "exec 9>/run/lock/wildstone-catalog.lock",
            "flock -n 9",
            "install -d -o root -g root -m 0700",
            'timeout 120 "${arcane[@]}" stop arcane',
            'test -z "$("${arcane[@]}" ps --status running -q arcane)"',
            "docker ps --quiet --filter label=com.docker.compose.project=wildstone-arcane --filter label=com.docker.compose.service=arcane",
            'export SOURCE="/srv/wildstone/private/catalog-source-custody/custody-$SESSION_ID/source"',
            'install -o root -g root -m 0600 /dev/null "$SOURCE/compose.yaml"',
            'sudoedit "$SOURCE/compose.yaml"',
            'project.metadata.contract.json',
            'desired_configuration_sha256',
            "chmod 0600",
        ):
            self.assertIn(command, script)
        author = re.search(
            r"```bash\n# catalog-custom-source-authoring\n(.*?)```",
            self.catalog, re.DOTALL,
        )
        self.assertIsNotNone(author)
        for command in (
            "python3 -m catalog prepare-source", "--metadata-contract",
            "--allowlist", "--project", "--service-id", "--host",
        ):
            self.assertIn(command, author.group(1))
        self.assertIn("sha256sum", self.catalog)
        self.assertNotIn('--source "/srv/wildstone/config/projects/$PROJECT"', script)
        self.assertNotIn("source_custody.py relocate", script)
        self.assertRegex(self.catalog_flat, r"(?is)restart Arcane only after.{0,180}unambiguous")
        syntax = subprocess.run(
            ["bash", "-n"], input=script, text=True, capture_output=True, env={},
        )
        self.assertEqual(0, syntax.returncode, syntax.stderr)

    def test_deliberate_reset_is_one_executable_fenced_catalog_procedure(self) -> None:
        block = re.search(
            r"```bash\n# catalog-reset-fenced-procedure\n(.*?)```",
            self.catalog, re.DOTALL,
        )
        self.assertIsNotNone(block)
        script = block.group(1)
        syntax = subprocess.run(
            ["bash", "-n"], input=script, text=True, capture_output=True, env={},
        )
        self.assertEqual(0, syntax.returncode, syntax.stderr)
        ordered = (
            "exec 9>/run/lock/wildstone-catalog.lock",
            "flock -n 9",
            'timeout 120 "${arcane[@]}" stop arcane',
            '"${arcane[@]}" ps --status running -q arcane',
            "docker ps --quiet --filter label=com.docker.compose.project=wildstone-arcane --filter label=com.docker.compose.service=arcane",
            'trap preserve_ambiguous EXIT HUP INT TERM',
            "python3 -m catalog reset-prepare",
            "sha256sum -- \"$REVIEWED_DIFF\"",
            'RESET_RESULT="$(python3 -m catalog reset \\',
            "git -C /srv/wildstone/config rev-parse HEAD",
            "python3 -m catalog status",
            'aggregate_exit',
            'trap - EXIT HUP INT TERM',
            '"${arcane[@]}" up -d --wait --wait-timeout 180 arcane',
        )
        positions = [script.index(token) for token in ordered]
        self.assertEqual(sorted(positions), positions)
        for option in (
            "--catalog-id", "--catalog-version", "--catalog-digest",
            "--diff-evidence", "--diff-sha256", "--private-diff-root",
        ):
            self.assertIn(option, script)
        self.assertNotIn("--fence-confirmed", script)
        self.assertRegex(
            self.catalog_flat,
            r"(?is)direct subcommand invocation.{0,160}unsupported.{0,160}operator policy",
        )
        self.assertRegex(
            self.catalog_flat,
            r"(?is)ambiguous.{0,180}(?:lock|journal).{0,180}evidence.{0,180}Arcane stopped",
        )

    def test_reset_status_readback_accepts_only_exact_target_and_aggregate_contract(self) -> None:
        block = re.search(
            r"```bash\n# catalog-reset-fenced-procedure\n(.*?)```",
            self.catalog, re.DOTALL,
        )
        self.assertIsNotNone(block)
        script = block.group(1)
        status_start = script.index('set +e\nSTATUS_RESULT="$(python3 -m catalog status')
        status_end = script.index('set -e', status_start)
        self.assertLess(status_start, status_end)
        validators = re.findall(r"python3 -c '([^']+)'", script)
        validator = next(code for code in validators if "aggregate_exit" in code)

        def verify(payload: dict, state: str, exit_code: int, host: str = "host_0123456789abcdef0123456789abcdef") -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-c", validator, "sample-app",
                 "svc_0123456789abcdef0123456789abcdef", state, str(exit_code), host],
                input=json.dumps(payload), text=True, capture_output=True,
            )

        digest = "a" * 64
        target = {
            "catalog": None, "changes": [],
            "name": "sample-app", "relative_path": "projects/sample-app",
            "service_id": "svc_0123456789abcdef0123456789abcdef",
            "designated_host": "host_0123456789abcdef0123456789abcdef",
            "desired_configuration_sha256": digest, "observed_sha256": digest,
            "ownership": "custom-project",
        }
        catalog = {"id": "sample-app", "version": "1", "digest": "b" * 64}
        other = dict(
            target, name="other", relative_path="projects/other",
            service_id="svc_11111111111111111111111111111111", state="modified",
            ownership="catalog-project",
            catalog={"id": "other", "version": "1", "digest": "c" * 64},
        )

        def record_for_state(state: str) -> dict:
            if state == "custom":
                return dict(target, state=state)
            return dict(target, state=state, ownership="catalog-project", catalog=catalog)

        for state, result, exit_code in (
            ("modified", "modified", 1),
            ("managed", "clean", 0),
            ("custom", "modified", 1),
        ):
            with self.subTest(state=state):
                projects = [record_for_state(state)]
                if result == "modified" and state != "modified":
                    projects.insert(0, other)
                payload = {
                    "schema_version": 1, "result": result, "projects": projects,
                }
                self.assertEqual(0, verify(payload, state, exit_code).returncode)
        wrong_host = dict(target, state="managed", designated_host="host_11111111111111111111111111111111")
        wrong_unrelated = dict(
            other, designated_host="host_11111111111111111111111111111111",
        )
        refused = [
            ({"schema_version": True, "result": "modified", "projects": [dict(target, state="modified")]}, "modified", 1),
            ({"schema_version": 1, "result": "clean", "projects": [dict(wrong_unrelated, state="managed"), dict(target, state="managed")]}, "managed", 0),
            ({"schema_version": 1, "result": "modified", "projects": [wrong_unrelated, dict(target, state="custom")]}, "custom", 1),
            ({"schema_version": 1, "result": "invalid", "projects": [dict(target, state="modified")]}, "modified", 2),
            ({"schema_version": 1, "result": "clean", "projects": [dict(target, state="custom")]}, "managed", 0),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, state="dirty"), dict(target, state="custom")]}, "custom", 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, state="pending"), dict(target, state="custom")]}, "custom", 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, state="unknown"), dict(target, state="custom")]}, "custom", 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(target, state="dirty")]}, "dirty", 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(target, state="modified"), dict(target, state="modified")]}, "modified", 1),
            ({"schema_version": 1, "result": "clean", "projects": [wrong_host]}, "managed", 0),
            ({"schema_version": 1, "result": "modified", "projects": [dict(wrong_host, state="modified")]}, "modified", 1),
            ({"schema_version": 1, "result": "clean", "projects": [dict(target, state="managed", designated_host=None)]}, "managed", 0),
            ({"schema_version": 1, "result": "clean", "projects": [dict(target, state="managed")]}, "managed", 0),
            ({"schema_version": 1, "result": "clean", "projects": [dict(record_for_state("managed"), catalog={"id": "BAD", "version": "1", "digest": "b" * 64})]}, "managed", 0),
            ({"schema_version": 1, "result": "clean", "projects": [dict(record_for_state("managed"), catalog={"id": "sample-app", "version": "01", "digest": "b" * 64})]}, "managed", 0),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, ownership="custom-project", catalog=None)]}, "modified", 1),
            ({"schema_version": 1, "result": "clean", "projects": [dict(target, state="custom", changes=["compose.yaml"])]}, "custom", 0),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, name="../escape", relative_path="projects/../escape"), dict(target, state="custom")]}, "custom", 1),
            ({"schema_version": 1, "result": "clean", "projects": [dict(target, state="managed", name="sample/app", relative_path="projects/sample/app")]}, "managed", 0),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, name="Other", relative_path="projects/Other"), dict(target, state="custom")]}, "custom", 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, name="other\u200b", relative_path="projects/other\u200b"), dict(target, state="custom")]}, "custom", 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, service_id="svc_" + "A" * 32), dict(target, state="custom")]}, "custom", 1),
            ({"schema_version": 1, "result": "clean", "projects": [dict(target, state="managed", designated_host="host_" + "A" * 32)]}, "managed", 0),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, relative_path="projects/./other"), dict(target, state="custom")]}, "custom", 1),
            ({"schema_version": 1, "result": "clean", "projects": [dict(target, state="custom", observed_sha256="d" * 64)]}, "custom", 0),
        ]
        for payload, state, exit_code in refused:
            with self.subTest(payload=payload):
                self.assertNotEqual(0, verify(payload, state, exit_code).returncode)

    def test_break_glass_homarr_and_public_ca_scope_are_explicit(self) -> None:
        self.assertIn("docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml config", self.catalog)
        self.assertRegex(self.catalog_flat, r"(?is)Arcane.{0,100}Homarr.{0,100}identity.{0,100}Caddy.{0,180}unavailable")
        self.assertRegex(self.catalog_flat, r"(?is)Caddy public root.{0,160}never.{0,80}private key")
        self.assertRegex(self.catalog_flat, r"(?is)Homarr remains a platform service.{0,100}rather than a catalog application")
        self.assertRegex(self.catalog_flat, r"(?is)catalog version 3.{0,100}Audiobookshelf.{0,120}first reviewed application")
        self.assertRegex(self.catalog_flat, r"(?is)Catalog metadata.{0,160}application link.{0,80}visibility")
        self.assertRegex(self.catalog_flat, r"(?is)supported authenticated Homarr OpenAPI REST")
        self.assertRegex(self.catalog_flat, r"(?is)receipt.{0,160}manual recovery")
        self.assertNotRegex(self.catalog_flat, r"(?is)conflict-preserving manual onboarding")
        self.assertRegex(self.catalog_flat, r"(?is)Catalog browsing.{0,100}installation UI.{0,80}#390")
        self.assertRegex(self.docs_flat, r"(?is)do(?:es)? not authorize.{0,100}live deployment")


if __name__ == "__main__":
    unittest.main()
