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
            "/srv/wildstone/platform/arcane/projects",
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

    def test_authority_and_managed_ownership_policy_are_explicit(self) -> None:
        text = read_runbook()
        for phrase in (
            "host-root equivalent",
            "direct Docker socket",
            "ARCANE_AUTO_UPDATE=false",
            "Git Sync",
            "managed",
            "custom-project",
            "custom",
            "modified",
            "dirty",
            "pending",
            "Caddy",
            "ARCANE_TRUSTED_PROXIES",
        ):
            self.assertIn(phrase.lower(), text.lower())
        self.assertRegex(text, r"(?is)socket proxy.{0,220}(?:not|isn't).{0,120}privilege boundary")
        self.assertRegex(text, r"(?is)household Owner.{0,180}(?:does not|never).{0,100}Arcane")
        self.assertRegex(text, r"(?is)Caddy.{0,180}(?:only|sole).{0,100}(?:HTTP|publisher)")
        self.assertRegex(text, r"(?is)trusted[_ -]prox(?:y|ies).{0,200}(?:exact|/32|subnet).{0,180}(?:network inspect|inspect)")

    def test_status_diff_keep_adopt_and_reset_are_deliberate(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        status = (
            "python3 platform/arcane/ownership.py status --repo /srv/wildstone/config "
            "--catalog /srv/wildstone/config/catalog/bundled/catalog-v1.json "
            "--known-hosts /srv/wildstone/config/platform/arcane/known-hosts.json "
            "--host-id \"$WILDSTONE_HOST_ID\""
        )
        self.assertGreaterEqual(commands.count(status), 4)
        self.assertIn("git -C /srv/wildstone/config status --short -- projects/", commands)
        self.assertIn("git -C /srv/wildstone/config diff --no-ext-diff -- projects/", commands)
        self.assertIn("# catalog-deliberate-reset", commands)
        self.assertRegex(text, r"(?is)Keep modified.{0,240}(?:leave|preserve).{0,80}bytes")
        self.assertRegex(text, r"(?is)Adopt.{0,500}desired_configuration_sha256.{0,300}(?:one|same).{0,100}commit")
        self.assertRegex(text, r"(?is)Arcane-local adoption.{0,600}(?:exclude|reject|never).{0,160}(?:secrets|state)")
        self.assertNotRegex(commands, r"(?im)git\s+(?:-C\s+\S+\s+)?reset\s+--hard|git\s+(?:-C\s+\S+\s+)?clean\b|git\s+(?:-C\s+\S+\s+)?push\b")


    def test_keep_diff_publish_and_reset_remain_deliberate(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        self.assertRegex(text, r"(?is)Keep modified.{0,240}byte-for-byte")
        self.assertIn("/srv/wildstone/private/catalog-diffs", commands)
        self.assertIn("ActionIntent(CustodyAction.RESET", commands)
        self.assertIn("GitResetSource(reviewed_commit)", commands)
        self.assertIn("publisher.prepare_reset", commands)
        self.assertIn("publisher.publish_action", commands)
        self.assertRegex(text, r"(?is)separate.{0,100}deployment approval")
        self.assertRegex(text, r"(?is)final ancestry observation.{0,180}immediately before.{0,100}journal unlink")
        self.assertRegex(text, r"(?is)parent-directory fsync.{0,80}linearizes completion")
        self.assertRegex(text, r"(?is)post-linearization movement.{0,100}outside its guarantee")
        reset = re.search(r"```bash\n# catalog-deliberate-reset\n(.*?)```", text, re.DOTALL).group(1)
        self.assertNotRegex(reset, r"(?im)git\s+(?:-C\s+\S+\s+)?(?:checkout|restore|reset|clean|push)\b")

    def test_managed_and_local_adoption_are_executable_and_validated(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        self.assertIn("docker compose -f /srv/wildstone/config/projects/<project>/compose.yaml config", commands)
        self.assertIn("python3 tools/architecture/check_compose.py", commands)
        local = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", text, re.DOTALL)
        self.assertIsNotNone(local)
        body = re.sub(r"\\\n\s*", "", local.group(1))
        for value in (
            "timeout 120 docker compose",
            "stop",
            "allowlist",
            "project.metadata.json",
            '-f "$destination/compose.yaml" config',
            "observed_sha256",
            "mv -- \"$source_root\" \"$preserved_source\"",
            "known-hosts.json",
            "ownership.py status",
            'git -C "$repo" commit',
            "up -d --wait --wait-timeout 180",
        ):
            self.assertIn(value, body)
        self.assertNotRegex(body, r"(?im)\b(?:cp|rsync)\b[^\n]*(?:/\.|\*)")
        self.assertRegex(text, r"(?is)preserve.{0,200}(?:Arcane-local|source).{0,200}separate destructive approval")
        validate = body.index("ProjectMetadata.from_json")
        stage = body.index('git -C /srv/wildstone/config add --')
        commit = body.index('git -C "$repo" commit')
        status = body.index("python3 platform/arcane/ownership.py status", commit)
        deploy = body.index('up -d --wait --wait-timeout 180', status)
        self.assertEqual([validate, stage, commit, status, deploy], sorted((validate, stage, commit, status, deploy)))
        self.assertNotIn("ownership.py status", body[body.index("sudoedit"):commit])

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

    def test_unified_publication_writer_fence_spans_commit_readback(self) -> None:
        text = read_runbook()
        match = re.search(
            r"```bash\n# catalog-publication-writer-fence\n(.*?)```", text, re.DOTALL,
        )
        self.assertIsNotNone(match)
        script = match.group(1)
        stop = 'timeout 120 "${arcane_compose[@]}" stop arcane'
        stopped = 'test -z "$("${arcane_compose[@]}" ps --status running -q arcane)"'
        publish = "python3 -m catalog publish"
        recover = "python3 -m catalog recover"
        status = "python3 -m catalog status"
        for command in (stop, stopped, publish, recover, status):
            self.assertIn(command, script)
        self.assertLess(script.index(stop), script.index(stopped))
        self.assertLess(script.index(stopped), script.index(publish))
        self.assertLess(script.index(publish), script.index(status))
        self.assertNotRegex(script, r"docker compose .*\b(?:up|down|start|restart)\b")
        self.assertNotRegex(script, r"docker compose -p .*\b(?:stop|up|down)\b")
        self.assertNotIn("/srv/wildstone/apps/", script)
        self.assertNotIn("rm -r", script)
        self.assertRegex(
            script,
            r"(?s)Arcane remains stopped.*manual recovery.*old source.*separate deployment",
        )

    def test_publication_writer_fence_relocates_into_separate_source_custody(self) -> None:
        script = re.search(
            r"```bash\n# catalog-publication-writer-fence\n(.*?)```",
            read_runbook(), re.DOTALL,
        ).group(1)
        stopped = 'test -z "$("${arcane_compose[@]}" ps --status running -q arcane)"'
        helper = "python3 platform/arcane/source_custody.py relocate"
        publish = "python3 -m catalog publish"
        required = (
            'source_custody_root=/srv/wildstone/private/catalog-source-custody',
            'transaction_root=/srv/wildstone/private/catalog-publication-transactions',
            'install -d -m 0700 "$source_custody_root" "$transaction_root"',
            'test -z "$(find "$transaction_root" -mindepth 1 -maxdepth 1 -print -quit)"',
            'source_device="$(stat -Lc %d "$source_root")"',
            'custody_device="$(stat -Lc %d "$source_custody_root")"',
            'test "$source_device" = "$custody_device"',
            'source_identity="$(stat -Lc \'%d:%i:%F\' "$source_root")"',
            helper,
            'test ! -e "$source_root"',
            'relocated_identity="$(stat -Lc \'%d:%i:%F\' "$relocated_source")"',
            'test "$source_identity" = "$relocated_identity"',
            '--source "$relocated_source"',
            '--private-root "$transaction_root"',
        )
        for value in required:
            self.assertIn(value, script)
        self.assertLess(script.index(stopped), script.index(helper))
        self.assertLess(script.index(helper), script.index(publish))
        publish_block = script[script.index(publish):script.index("python3 -m catalog status")]
        self.assertNotIn('--source "$source_root"', publish_block)
        self.assertNotIn("safe_copy.py", script)
        self.assertNotRegex(script, r"(?m)^\s*(?:mv|cp)\s")
        self.assertIn('case "$custody_real/" in "$arcane_real"/*|"$transaction_real"/*)', script)
        self.assertIn('case "$relocated_real/" in "$arcane_real"/*|"$transaction_real"/*)', script)
        self.assertIn("renameat2(2) RENAME_NOREPLACE", script)
        syntax = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
        self.assertEqual(0, syntax.returncode, syntax.stderr)
        helper_source = (ROOT / "platform" / "arcane" / "source_custody.py").read_text(encoding="utf-8")
        self.assertIn("RENAME_NOREPLACE", helper_source)
        self.assertGreaterEqual(helper_source.count("os.fsync("), 3)
        self.assertIn('root_fd = os.open("/", _NOFOLLOW_DIR)', helper_source)
        self.assertIn("SourceCustodyBudget", helper_source)
        self.assertIn("before_final_revalidation", helper_source)
        self.assertNotIn("os.listdir", helper_source)
        self.assertNotIn("list(os.scandir", helper_source)

    def test_publication_writer_fence_keeps_relocated_source_for_recovery(self) -> None:
        script = re.search(
            r"```bash\n# catalog-publication-writer-fence\n(.*?)```",
            read_runbook(), re.DOTALL,
        ).group(1)
        recover = script.index("python3 -m catalog recover")
        self.assertGreater(script.index('test "$relocated_identity" =', recover), recover)
        self.assertGreater(script.index('test "$relocated_digest" =', recover), recover)
        self.assertGreater(script.index('test -z "$(find "$transaction_root"', recover), recover)
        self.assertNotRegex(script, r"(?m)^(?:rm|rmdir|unlink)\b.*(?:custody|relocated)")

    def test_publisher_has_no_manager_application_deploy_or_data_authority(self) -> None:
        source = (ROOT / "catalog" / "publication.py").read_text(encoding="utf-8")
        for forbidden in (
            "docker compose up", "docker compose down", "docker compose stop",
            "docker compose start", "/srv/wildstone/apps/", "deploy", "reconcile",
        ):
            self.assertNotIn(forbidden, source)

    def test_adoption_metadata_validation_refuses_other_project_binding_before_commit(self) -> None:
        text = read_runbook()
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", text, re.DOTALL).group(1)
        validation = re.search(r"# arcane-adoption-metadata-validation\n(.*?)\nPY", script, re.DOTALL).group(1)
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "repo"
            destination = repo / "projects" / "adopted"
            digest = write_custom_project(destination, "other", "svc_22222222222222222222222222222222")
            _catalog, known_hosts = write_ownership_inputs(repo, ["other"])
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "arcane-test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Arcane Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "baseline"], check=True)
            before = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
            deployed = repo / "deployment-invoked"
            validation = validation.replace(
                'sys.path.insert(0, "/srv/wildstone/config")',
                f'sys.path.insert(0, "{ROOT}")',
            ).replace(
                'Path("/srv/wildstone/config/projects")',
                f'Path("{repo / "projects"}")',
            )
            command = [
                "python3", "-c", validation,
                str(destination / "project.metadata.json"), digest, "adopted",
                str(destination), str(known_hosts), HOST_ID,
            ]
            result = subprocess.run(command, capture_output=True)
            self.assertNotEqual(0, result.returncode)
            after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, text=True, capture_output=True).stdout.strip()
            self.assertEqual(before, after)
            self.assertFalse(deployed.exists())

    def test_adoption_uses_bounded_descriptor_relative_safe_copier(self) -> None:
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        self.assertIn('python3 platform/arcane/safe_copy.py --source "$source_root" --destination "$candidate_root" --allowlist "$allowlist"', script)
        self.assertIn('python3 platform/arcane/safe_copy.py --source "$candidate_root" --destination "$destination" --allowlist "$allowlist"', script)
        self.assertNotIn('while IFS= read -r relative', script)
        self.assertNotIn('install -m 0600 -D', script)

    def test_adoption_bind_relocation_guard_runs_before_writers_or_mutation(self) -> None:
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        preflight = 'python3 platform/arcane/compose_bind_guard.py preflight --compose "$source_root/compose.yaml" --source-project-directory "$source_root" --destination-project-directory "$destination" --baseline "$bind_baseline"'
        staged_copy = 'python3 platform/arcane/safe_copy.py --source "$source_root" --destination "$candidate_root" --allowlist "$allowlist"'
        staged_verify = 'python3 platform/arcane/compose_bind_guard.py verify --compose "$candidate_root/compose.yaml" --compose-root "$candidate_root" --project-directory "$destination" --baseline "$bind_baseline"'
        manager_stop = 'timeout 120 "${arcane_compose[@]}" stop arcane'
        local_stop = 'timeout 120 docker compose -p "$project" -f "$source_root/compose.yaml" stop'
        publish_copy = 'python3 platform/arcane/safe_copy.py --source "$candidate_root" --destination "$destination" --allowlist "$allowlist"'
        published_verify = 'python3 platform/arcane/compose_bind_guard.py verify --compose "$destination/compose.yaml" --compose-root "$destination" --project-directory "$destination" --baseline "$bind_baseline"'
        for command in (preflight, staged_copy, staged_verify, manager_stop, local_stop, publish_copy, published_verify):
            self.assertIn(command, script)
        self.assertLess(script.index(preflight), script.index('install -d -o root -g root -m 0700 "$recovery_root"'))
        actual_manager_stop = script.rindex(manager_stop)
        self.assertLess(script.index(preflight), actual_manager_stop)
        self.assertLess(script.index(staged_copy), script.index(staged_verify))
        self.assertLess(script.index(staged_verify), actual_manager_stop)
        self.assertLess(actual_manager_stop, script.index(local_stop))
        self.assertLess(script.index(local_stop), script.index(publish_copy))
        self.assertLess(script.index(publish_copy), script.index(published_verify))
        self.assertLess(script.index(published_verify), script.index('git -C /srv/wildstone/config add'))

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

    def test_adoption_stops_arcane_manager_for_the_whole_ownership_transaction(self) -> None:
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        manager = 'arcane_compose=(docker compose --env-file /srv/wildstone/config/platform/arcane/compose.env -f platform/arcane/compose.yaml)'
        stop = 'timeout 120 "${arcane_compose[@]}" stop arcane'
        stopped = 'test -z "$("${arcane_compose[@]}" ps --status running -q arcane)"'
        local_stop = 'timeout 120 docker compose -p "$project" -f "$source_root/compose.yaml" stop'
        self.assertIn(manager, script)
        self.assertIn(stop, script)
        self.assertIn(stopped, script)
        self.assertLess(script.index(stop), script.index(stopped))
        self.assertLess(script.index(stopped), script.index(local_stop))
        publish_copy = 'python3 platform/arcane/safe_copy.py --source "$candidate_root" --destination "$destination" --allowlist "$allowlist"'
        self.assertLess(script.index(local_stop), script.index(publish_copy))
        restart = re.search(r"restart_arcane_and_verify\(\) \{(.*?)\n\}", script, re.DOTALL)
        self.assertIsNotNone(restart)
        self.assertIn('up -d --wait --wait-timeout 180 arcane', restart.group(1))
        self.assertIn('docker inspect', restart.group(1))
        self.assertIn('docker exec', restart.group(1))
        recovery = re.search(r"adoption_recover\(\) \{(.*?)\n\}", script, re.DOTALL).group(1)
        self.assertGreaterEqual(recovery.count('restart_arcane_and_verify'), 2)
        self.assertLess(script.rindex('restart_arcane_and_verify'), script.index('adoption_complete=1'))
        self.assertRegex(recovery, r"(?s)unexpected adoption HEAD.*Arcane remains stopped.*do not restart.*ownership.*duplicate")

    def test_adoption_recovery_restarts_arcane_only_after_all_invariants_pass(self) -> None:
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        recovery = re.search(r"adoption_recover\(\) \{(.*?)\n\}", script, re.DOTALL).group(1)
        self.assertIn("recovery_invariants=0", recovery)
        self.assertIn("verify_recovered_ownership", script)
        self.assertIn("verify_direct_compose_running", script)
        self.assertGreaterEqual(recovery.count("if (( recovery_invariants == 0 )); then"), 2)
        self.assertGreaterEqual(recovery.count("stop_arcane_and_verify || true"), 2)
        self.assertRegex(recovery, r"(?s)recovery invariants failed.*Arcane remains stopped.*manual recovery")
        late = "# adoption-fault-after-arcane-restart"
        self.assertIn(late, script)
        self.assertLess(script.index('restart_arcane_and_verify "$destination/compose.yaml"', script.index("# adoption-fault-after-ps")), script.index(late))
        self.assertLess(script.index(late), script.rindex("ownership.py status"))

    def test_adoption_lock_refuses_second_session_before_mutation(self) -> None:
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        lock = 'exec 8>/run/lock/wildstone-arcane-adoption.lock\nflock -n 8 || { echo \'refuse: Arcane adoption already in progress\' >&2; exit 73; }'
        self.assertIn(lock, script); self.assertLess(script.index(lock), script.index("printf 'Reviewed project slug:"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); lock_path = root / "lock"; ready = root / "ready"; release = root / "release"; loser_mutation = root / "loser-mutated"
            holder = subprocess.Popen(["bash", "-c", 'exec 8>"$1"; flock -n 8 || exit 73; : >"$2"; while test ! -e "$3"; do sleep 0.02; done', "bash", str(lock_path), str(ready), str(release)])
            for _ in range(250):
                if ready.exists(): break
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            loser = subprocess.run(["bash", "-c", 'exec 8>"$1"; flock -n 8 || exit 73; : >"$2"', "bash", str(lock_path), str(loser_mutation)])
            self.assertEqual(73, loser.returncode); self.assertFalse(loser_mutation.exists())
            release.touch(); self.assertEqual(0, holder.wait(timeout=5))

    def test_adoption_precommit_rejects_full_cached_contamination(self) -> None:
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        block = re.search(r"# adoption-precommit-validation\n(.*?)\n# adoption-fault-after-commit", script, re.DOTALL)
        self.assertIsNotNone(block)
        source = block.group(1)
        self.assertIn('git -C "$repo" diff --cached --name-only -z', source)
        self.assertIn('git -C "$repo" commit -m "ops(arcane): adopt $project" --only --', source)
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory); project = repo / "projects/demo"; metadata = project / "project.metadata.json"; unrelated = repo / "unrelated.txt"
            project.mkdir(parents=True); metadata.write_text("before\n"); unrelated.write_text("before\n")
            subprocess.run(["git", "init", "-q", str(repo)], check=True); subprocess.run(["git", "-C", str(repo), "config", "user.email", "arcane-test@example.invalid"], check=True); subprocess.run(["git", "-C", str(repo), "config", "user.name", "Arcane Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True); subprocess.run(["git", "-C", str(repo), "commit", "-qm", "baseline"], check=True)
            pre = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True, check=True).stdout.strip()
            metadata.write_text("after\n"); (project / "compose.yaml").write_text("services: {}\n"); unrelated.write_text("contaminated\n")
            subprocess.run(["git", "-C", str(repo), "add", "projects/demo", "unrelated.txt"], check=True)
            command = source.replace('/srv/wildstone/config', str(repo))
            result = subprocess.run(["bash", "-c", f'set -Eeuo pipefail; repo={repo}; project=demo; pre_head={pre}; {command}'], text=True, capture_output=True)
            self.assertNotEqual(0, result.returncode)
            self.assertEqual(pre, subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True, check=True).stdout.strip())
            self.assertIn("unrelated.txt", subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--name-only"], text=True, capture_output=True, check=True).stdout.splitlines())

    def test_adoption_recovery_classifies_fresh_head_before_mutation(self) -> None:
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        commit = 'git -C "$repo" commit -m "ops(arcane): adopt $project" --only -- "projects/$project"'
        marker = "# adoption-fault-after-commit"
        self.assertRegex(script, re.escape(commit) + r"\n" + re.escape(marker))
        self.assertNotIn("commit_succeeded", script)
        recovery = re.search(r"adoption_recover\(\) \{(.*?)\n\}", script, re.DOTALL).group(1)
        self.assertIn('current_head="$(git -C "$repo" rev-parse HEAD)"', recovery)
        self.assertIn('if test "$current_head" != "$pre_head"', recovery)
        self.assertIn("manual recovery required: unexpected adoption HEAD", recovery)

    def test_adoption_unexpected_head_preserves_all_bytes_for_manual_recovery(self) -> None:
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        expected = "expected_adoption_commit() {" + re.search(r"expected_adoption_commit\(\) \{(.*?)\n\}", script, re.DOTALL).group(1) + "\n}"
        recovery = "adoption_recover() {" + re.search(r"adoption_recover\(\) \{(.*?)\n\}", script, re.DOTALL).group(1) + "\n}"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); repo = root / "repo"
            destination = repo / "projects/demo"; preserved = root / "preserved/demo"; source = root / "local/demo"; quarantine = root / "quarantine"; state = root / "state"
            write_custom_project(destination, "demo", "svc_44444444444444444444444444444444")
            shutil.copytree(destination, preserved)
            catalog, known_hosts = write_ownership_inputs(repo, ["demo"])
            state.mkdir()
            payload = (destination / "compose.yaml").read_bytes()
            subprocess.run(["git", "init", "-q", str(repo)], check=True); subprocess.run(["git", "-C", str(repo), "config", "user.email", "arcane-test@example.invalid"], check=True); subprocess.run(["git", "-C", str(repo), "config", "user.name", "Arcane Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True); subprocess.run(["git", "-C", str(repo), "commit", "-qm", "baseline"], check=True)
            pre_head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True, check=True).stdout.strip(); pre_index = subprocess.run(["git", "-C", str(repo), "write-tree"], text=True, capture_output=True, check=True).stdout.strip()
            subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-qm", "concurrent unexpected commit"], check=True)
            unexpected = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True, check=True).stdout.strip()
            body = f'''set -Eeuo pipefail
repo={repo!s}; project=demo; source_root={source!s}; destination={destination!s}; preserved_source={preserved!s}; quarantine_root={quarantine!s}; recovery_root={state!s}; catalog={catalog!s}; known_hosts={known_hosts!s}; host_id={HOST_ID}
arcane_compose=(true)
pre_head={pre_head}; pre_index={pre_index}; adoption_complete=0; adoption_phase=source-moved; writers_stopped=1; observed_sha256={'a'*64}
{expected}
{recovery}
trap adoption_recover ERR EXIT
false
'''
            result = subprocess.run(["bash", "-c", body], text=True, capture_output=True)
            self.assertNotEqual(0, result.returncode); self.assertIn("manual recovery required: unexpected adoption HEAD", result.stderr)
            self.assertEqual(unexpected, subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True, check=True).stdout.strip())
            self.assertEqual(payload, (destination / "compose.yaml").read_bytes()); self.assertEqual(payload, (preserved / "compose.yaml").read_bytes()); self.assertFalse(source.exists()); self.assertFalse(quarantine.exists())
            self.assertEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True, capture_output=True, check=True).stdout.strip(), subprocess.run(["git", "-C", str(repo), "write-tree"], text=True, capture_output=True, check=True).stdout.strip())

    def test_arcane_local_adoption_fault_phases_preserve_git_and_single_ownership(self) -> None:
        script = re.search(r"```bash\n# arcane-local-adoption-script\n(.*?)```", read_runbook(), re.DOTALL).group(1)
        self.assertIn("trap adoption_recover ERR EXIT", script)
        phases = (
            "# adoption-fault-after-copy", "# adoption-fault-after-source-move",
            "# adoption-fault-after-metadata-edit", "# adoption-fault-after-git-add",
            "# adoption-fault-after-commit", "# adoption-fault-after-status",
            "# adoption-fault-after-deploy", "# adoption-fault-after-ps",
            "concurrent-unrelated-add", "manager-recreation-race",
            "precommit-restoration-failure", "late-final-collision",
        )
        for marker in phases:
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as directory:
                root = Path(directory); repo = root / "repo"; source = root / "local" / "demo"
                destination = repo / "projects" / "demo"; preserved = root / "preserved" / "demo"
                quarantine = root / "quarantine"; allowlist = root / "allowlist"
                digest = write_custom_project(source, "demo", "svc_33333333333333333333333333333333")
                edited = root / "edited-metadata.json"
                edited.write_bytes((source / "project.metadata.json").read_bytes())
                (source / "project.metadata.json").unlink()
                payload = (source / "compose.yaml").read_bytes()
                for path in source.iterdir():
                    os.chmod(path, 0o600)
                allowlist.write_text("compose.rendered.json\ncompose.yaml\n")
                catalog, known_hosts = write_ownership_inputs(repo, ["demo"])
                (repo / "unrelated.txt").write_text("before\n")
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                subprocess.run(["git", "-C", str(repo), "config", "user.email", "arcane-test@example.invalid"], check=True)
                subprocess.run(["git", "-C", str(repo), "config", "user.name", "Arcane Test"], check=True)
                subprocess.run(["git", "-C", str(repo), "add", "."], check=True); subprocess.run(["git", "-C", str(repo), "commit", "-qm", "baseline"], check=True)
                baseline_head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True, check=True).stdout.strip()
                bindir = root / "bin"; bindir.mkdir(); docker = bindir / "docker"
                docker.write_text("""#!/bin/sh
echo "$*" >> "$DOCKER_LOG"
case " $* " in
  *" platform/arcane/compose.yaml stop arcane "*) rm -f "$MANAGER_RUNNING"; : > "$MANAGER_STOPPED" ;;
  *" platform/arcane/compose.yaml ps --status running -q arcane "*) test -e "$MANAGER_RUNNING" && printf '%s\n' manager-id ;;
  *" platform/arcane/compose.yaml ps -q arcane "*) test -e "$MANAGER_RUNNING" && printf '%s\n' manager-id ;;
  *" platform/arcane/compose.yaml up -d --wait --wait-timeout 180 arcane "*) : > "$MANAGER_RUNNING" ;;
  *" inspect "*) printf '%s\n' healthy ;;
  *" exec manager-id test -f "*) exit 0 ;;
  *" ps --status running -q "*) case " $* " in *"$LOCAL_ROOT"*) test -e "$LOCAL_RUNNING" && printf '%s\n' local-id;; *"$MANAGED_ROOT"*) test -e "$MANAGED_RUNNING" && printf '%s\n' managed-id;; esac ;;
  *" up -d "*) case " $* " in *"$LOCAL_ROOT"*) : > "$LOCAL_RUNNING";; *"$MANAGED_ROOT"*) : > "$MANAGED_RUNNING";; esac ;;
esac
exit 0
"""); docker.chmod(0o755)
                candidate = script.replace("cd /srv/wildstone", f"cd {ROOT}")
                replacements = {
                    'source_root="/srv/wildstone/platform/arcane/projects/$project"': f'source_root="{source}"',
                    'destination="/srv/wildstone/config/projects/$project"': f'destination="{destination}"',
                    'preserved_source="/srv/wildstone/platform/arcane/adoption-sources/$project"': f'preserved_source="{preserved}"',
                    'quarantine_root="/srv/wildstone/platform/arcane/adoption-quarantine"': f'quarantine_root="{quarantine}"',
                    'allowlist="/run/wildstone/${project}.adoption-allowlist"': f'allowlist="{allowlist}"',
                    'repo=/srv/wildstone/config': f'repo="{repo}"',
                    'recovery_root="/run/wildstone/arcane-adoption-$project.$$"': f'recovery_root="{root / "recovery"}"',
                    'sudoedit "$metadata"': 'install -m 0600 "$EDITED_METADATA" "$metadata"',
                    'python3 platform/arcane/compose_bind_guard.py': 'true',
                    '/srv/wildstone/config': str(repo),
                    '/srv/wildstone/platform/arcane/projects': str(root / "local"),
                    'sys.path.insert(0, "/srv/wildstone/platform/arcane")': f'sys.path.insert(0, "{ROOT / "platform/arcane"}")',
                    'sys.path.insert(0, "' + str(repo) + '")': f'sys.path.insert(0, "{ROOT}")',
                    'Path("' + str(repo / "projects") + '")': f'Path("{repo / "projects"}")',
                    '/srv/wildstone/platform/arcane': str(ROOT / "platform/arcane"),
                    'python3 tools/architecture/check_compose.py': 'true # isolated fixture',
                    '/run/lock': str(root / "lockdir"),
                    ' -o root -g root': '',
                }
                for old, new in replacements.items(): candidate = candidate.replace(old, new)
                recreated = root / "manager-recreated-local"
                if marker == "concurrent-unrelated-add":
                    candidate = candidate.replace("# adoption-fault-after-git-add", "# adoption-fault-after-git-add\nprintf 'after\\n' > \"$repo/unrelated.txt\"\ngit -C \"$repo\" add -- unrelated.txt")
                elif marker == "manager-recreation-race":
                    candidate = candidate.replace(
                        "# adoption-fault-after-source-move",
                        "# adoption-fault-after-source-move\n"
                        "if test -e \"$MANAGER_RUNNING\"; then install -d \"$source_root\"; cp \"$preserved_source/compose.yaml\" \"$source_root/compose.yaml\"; : > \"$RECREATED\"; fi\n"
                        "false",
                    )
                elif marker == "precommit-restoration-failure":
                    candidate = candidate.replace(
                        "# adoption-fault-after-source-move",
                        "# adoption-fault-after-source-move\nmv \"$preserved_source\" \"$preserved_source.blocked\"\nfalse",
                    )
                elif marker == "late-final-collision":
                    (repo / ".git" / "info" / "exclude").write_text("projects/collision/\n")
                    candidate = candidate.replace(
                        "# adoption-fault-after-arcane-restart",
                        "# adoption-fault-after-arcane-restart\n"
                        "install -d \"$source_root\" \"$repo/projects/collision\"\n"
                        "cp \"$preserved_source/compose.yaml\" \"$source_root/compose.yaml\"\n"
                        "cp \"$preserved_source/compose.yaml\" \"$repo/projects/collision/compose.yaml\"\n"
                        "cp \"$metadata\" \"$repo/projects/collision/project.metadata.json\"",
                    )
                else:
                    candidate = candidate.replace(marker, marker + "\nfalse")
                local_running = root / "local-running"; managed_running = root / "managed-running"
                manager_running = root / "manager-running"; manager_running.touch()
                manager_stopped = root / "manager-stopped"; docker_log = root / "docker.log"
                env = {**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"], "EDITED_METADATA": str(edited), "WILDSTONE_HOST_ID": HOST_ID, "LOCAL_ROOT": str(root / "local"), "MANAGED_ROOT": str(destination), "LOCAL_RUNNING": str(local_running), "MANAGED_RUNNING": str(managed_running), "MANAGER_RUNNING": str(manager_running), "MANAGER_STOPPED": str(manager_stopped), "DOCKER_LOG": str(docker_log), "RECREATED": str(recreated)}
                script_file = root / "adopt.sh"; script_file.write_text(candidate)
                result = subprocess.run(["bash", str(script_file)], input="demo\n", text=True, env=env, capture_output=True)
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertTrue(manager_stopped.exists(), result.stdout + result.stderr)
                failed_recovery = marker in {"concurrent-unrelated-add", "precommit-restoration-failure", "late-final-collision"}
                self.assertEqual(not failed_recovery, manager_running.exists(), result.stdout + result.stderr)
                self.assertFalse(recreated.exists(), result.stdout + result.stderr)
                status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain=v1"], text=True, capture_output=True, check=True).stdout
                if marker == "concurrent-unrelated-add": self.assertEqual("M  unrelated.txt\n", status)
                else: self.assertEqual("", status)
                current_head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True, check=True).stdout.strip()
                post_commit = marker in phases[4:8] or marker == "late-final-collision"
                if marker == "late-final-collision":
                    self.assertTrue(source.exists())
                    self.assertTrue(destination.exists())
                    self.assertTrue(preserved.exists())
                    self.assertIn("final ownership status failed after Arcane restart", result.stderr)
                    continue
                if not post_commit:
                    self.assertEqual(baseline_head, current_head); self.assertFalse(destination.exists())
                    if marker == "precommit-restoration-failure":
                        self.assertFalse(source.exists()); self.assertFalse(preserved.exists()); self.assertTrue(Path(str(preserved) + ".blocked").exists())
                    else:
                        self.assertTrue(source.exists()); self.assertFalse(preserved.exists())
                    self.assertEqual(not failed_recovery, local_running.exists(), result.stdout + result.stderr)
                    quarantined = list(quarantine.glob("demo.partial.*")); self.assertEqual(1, len(quarantined)); self.assertEqual(payload, (quarantined[0] / "compose.yaml").read_bytes())
                    reviewed = quarantined[0] / "project.metadata.json"
                    if marker in phases[2:4] or marker == "concurrent-unrelated-add": self.assertEqual(edited.read_bytes(), reviewed.read_bytes())
                    else: self.assertFalse(reviewed.exists())
                    self.assertEqual({HOST_ID: ["demo"]}, json.loads(known_hosts.read_text())["hosts"])
                else:
                    self.assertNotEqual(baseline_head, current_head, result.stdout + result.stderr); self.assertFalse(source.exists()); self.assertTrue(destination.exists()); self.assertTrue(preserved.exists()); self.assertTrue(managed_running.exists()); self.assertFalse(local_running.exists())
                    ownership = subprocess.run(["python3", str(ROOT / "platform/arcane/ownership.py"), "status", "--repo", str(repo), "--catalog", str(catalog), "--known-hosts", str(known_hosts), "--host-id", HOST_ID], capture_output=True)
                    self.assertEqual(0, ownership.returncode, ownership.stderr.decode())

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

    def test_rotation_and_exact_rollback_are_non_destructive(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        self.assertRegex(text, r"(?is)current-password rotation.{0,500}/api/auth/password")
        self.assertRegex(text, r"(?is)projection/recreate.{0,160}does \*\*not\*\* rotate the current database password")
        self.assertRegex(text, r"(?is)encryption-key non-rotation.{0,800}backup.{0,300}(?:old key|old.*key).{0,300}escalat")
        self.assertIn("read -r reviewed_commit", commands)
        self.assertIn("GitResetSource(reviewed_commit)", commands)
        self.assertRegex(text, r"(?is)rollback.{0,500}/srv/wildstone/platform/arcane/data.{0,120}(?:preserve|unchanged|never)")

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


if __name__ == "__main__":
    unittest.main()
