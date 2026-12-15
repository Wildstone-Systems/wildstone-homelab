#!/usr/bin/env python3
"""Isolated real smoke for the shipped Audiobookshelf installer."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from catalog.tests.test_audiobookshelf_installer import HomarrFixture, TEST_API_KEY, TEST_HOST_ID


PROJECT = ROOT / "catalog/bundled/projects/audiobookshelf"
MAX_OUTPUT = 32_768


class SmokeError(Exception):
    pass


def run(argv, *, env=None, timeout=300, allowed=(0,), action="bounded command"):
    try:
        completed = subprocess.run(
            argv, cwd=PROJECT, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SmokeError(f"{action} failed") from None
    if len(completed.stdout) + len(completed.stderr) > MAX_OUTPUT:
        raise SmokeError(f"{action} output exceeded")
    if completed.returncode not in allowed:
        raise SmokeError(f"{action} refused")
    return completed.stdout.strip()


def execute():
    if os.geteuid() != 0:
        raise SmokeError("real installer qualification requires root to provision 1000:1000 ownership")
    token = "abs-installer-" + secrets.token_hex(6)
    root = Path(tempfile.mkdtemp(prefix=token + "-", dir="/dev/shm"))
    project_name = token
    network_name = token + "-routing"
    fixture_project = root / "project"; fixture_project.mkdir(mode=0o750)
    installer = fixture_project / "qualification_install.py"
    installer.write_text(
        "import importlib.util\nfrom pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('qualified_installer', {str(PROJECT / 'install.py')!r})\n"
        "module = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n"
        f"module.COMPOSE_FILE = Path({str(fixture_project / 'compose.yaml')!r})\n"
        f"module.NETWORK = {network_name!r}\n"
        "raise SystemExit(module.main())\n",
        encoding="utf-8",
    )
    compose_text = (PROJECT / "compose.yaml").read_text(encoding="utf-8")
    compose_text = compose_text.replace("name: audiobookshelf\n", f"name: {project_name}\n", 1)
    compose_text = compose_text.replace("  audiobookshelf:\n", f"  audiobookshelf:\n    labels:\n      org.wildstone.qualification: {token}\n", 1)
    compose_text = compose_text.replace("    name: wildstone-routing\n", f"    name: {network_name}\n", 1)
    (fixture_project / "compose.yaml").write_text(compose_text, encoding="utf-8")
    app = root / "app"; books = root / "books-archive"; podcasts = root / "podcasts-archive"
    for path in (app, books, podcasts):
        path.mkdir(mode=0o750)
        os.chown(path, 1000, 1000)
        os.chmod(path, 0o750)
    for name in ("config", "metadata", "audiobooks", "podcasts"):
        path = app / name
        path.mkdir(mode=0o750)
        os.chown(path, 1000, 1000)
        os.chmod(path, 0o750)
    env = os.environ.copy()
    for key in ("CONFIG_PATH", "METADATA_PATH", "AUDIOBOOKS_PATH", "PODCASTS_PATH",
                "AUDIOBOOK_ARCHIVE_PATH", "PODCAST_ARCHIVE_PATH", "TZ"):
        env.pop(key, None)
    base = ["docker", "compose", "--env-file", str(app / "config" / ".wildstone-audiobookshelf.env"),
            "-f", str(fixture_project / "compose.yaml")]
    created_network = False
    homarr_fixture = None
    homarr = None
    try:
        run(["docker", "network", "create", "--label", f"org.wildstone.qualification={token}", network_name],
            action="Docker network creation")
        created_network = True
        homarr_fixture = HomarrFixture(); homarr = homarr_fixture.__enter__()
        key = root / "homarr.key"; key.write_text(TEST_API_KEY + "\n", encoding="utf-8"); key.chmod(0o600)
        existing = run(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project_name}"])
        if existing:
            raise SmokeError("pre-existing Audiobookshelf project refused")
        command = [
            sys.executable, "-B", str(installer),
            "--app-root", str(app), "--audiobook-archive", str(books),
            "--podcast-archive", str(podcasts), "--url", "https://audiobooks.example.test",
            "--host-id", TEST_HOST_ID, "--homarr-url", homarr.url, "--homarr-board", "Home", "--homarr-api-key-file", str(key),
            "--wait-timeout", "240",
        ]
        run(command, timeout=300, action="first installer run")
        first = run(base + ["ps", "-q", "audiobookshelf"], env=env)
        if not first or "\n" in first:
            raise SmokeError("first installer container identity refused")
        first_record = json.loads(run(["docker", "inspect", first]))[0]
        first_started = first_record["State"]["StartedAt"]
        receipt = app / "config" / ".wildstone-audiobookshelf-homarr.json"
        receipt_identity = (receipt.stat().st_dev, receipt.stat().st_ino, receipt.stat().st_mtime_ns)
        config = app / "config" / ".wildstone-audiobookshelf.env"
        config_identity = (config.stat().st_dev, config.stat().st_ino, config.stat().st_mtime_ns)
        run(base + ["config"], env=env)
        sentinel = app / "metadata" / "installer-rerun-sentinel"
        sentinel.write_text("preserve", encoding="utf-8")
        run(command, timeout=300, action="installer rerun")
        second = run(base + ["ps", "-q", "audiobookshelf"], env=env)
        second_record = json.loads(run(["docker", "inspect", second]))[0]
        if (second != first or second_record["State"]["StartedAt"] != first_started
                or second_record["State"]["Health"]["Status"] != "healthy"
                or sentinel.read_text(encoding="utf-8") != "preserve"
                or receipt_identity != (receipt.stat().st_dev, receipt.stat().st_ino, receipt.stat().st_mtime_ns)
                or config_identity != (config.stat().st_dev, config.stat().st_ino, config.stat().st_mtime_ns)
                or [path for path, _value in homarr.posts] != ["/api/apps", "/api/boards/items"]):
            raise SmokeError("installer rerun was not idempotent")
        config_backup = root / "config-backup"
        expected_config = config.read_bytes(); expected_receipt = receipt.read_bytes()
        run(base + ["down", "--remove-orphans"], env=env, timeout=120)
        shutil.copytree(app / "config", config_backup, copy_function=shutil.copy2)
        shutil.rmtree(app / "config")
        shutil.copytree(config_backup, app / "config", copy_function=shutil.copy2)
        for restored_path in (app / "config", *(app / "config").rglob("*")):
            os.chown(restored_path, 1000, 1000)
        os.chmod(app / "config", 0o750)
        run(base + ["config"], env=env)
        run(command, timeout=300, action="restored installer run")
        restored = run(base + ["ps", "-q", "audiobookshelf"], env=env)
        restored_record = json.loads(run(["docker", "inspect", restored]))[0]
        if (config.read_bytes() != expected_config or receipt.read_bytes() != expected_receipt
                or restored_record["State"]["Health"]["Status"] != "healthy"
                or [path for path, _value in homarr.posts] != ["/api/apps", "/api/boards/items"]):
            raise SmokeError("config backup restore did not preserve installer state")
        return {"result": "pass", "container_id_preserved": True,
                "start_timestamp_preserved": True, "health": "healthy",
                "homarr_app_and_tile_idempotent": True, "receipt_identity_preserved": True,
                "installer_config_identity_preserved": True, "direct_compose_config": True,
                "config_backup_restore_preserved_installer_state": True,
                "cleanup": "pending"}
    finally:
        try:
            if (app / "config" / ".wildstone-audiobookshelf.env").is_file():
                run(base + ["down", "--remove-orphans"], env=env, timeout=120, allowed=(0, 1))
        finally:
            if homarr_fixture is not None:
                homarr_fixture.__exit__(None, None, None)
            if created_network:
                observed = run(["docker", "network", "inspect", network_name, "--format", "{{.Id}}"], allowed=(0, 1))
                if observed:
                    run(["docker", "network", "rm", observed], timeout=30)
            shutil.rmtree(root, ignore_errors=True)


def main(argv=None):
    if (sys.argv[1:] if argv is None else argv): return 2
    try:
        evidence = execute(); evidence["cleanup"] = "exact test project/temp roots and test-created network absent"
        print(json.dumps(evidence, sort_keys=True, separators=(",", ":")))
        return 0
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)): raise
        print(json.dumps({"result": "failed", "error": str(error) if isinstance(error, SmokeError) else "operation failed"}, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
