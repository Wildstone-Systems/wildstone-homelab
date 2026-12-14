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
from catalog.tests.test_audiobookshelf_installer import HomarrFixture, TEST_API_KEY


PROJECT = ROOT / "catalog/bundled/projects/audiobookshelf"
INSTALLER = PROJECT / "install.py"
MAX_OUTPUT = 32_768


class SmokeError(Exception):
    pass


def run(argv, *, env=None, timeout=300, allowed=(0,)):
    try:
        completed = subprocess.run(
            argv, cwd=PROJECT, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SmokeError("bounded command failed") from None
    if len(completed.stdout) + len(completed.stderr) > MAX_OUTPUT:
        raise SmokeError("bounded command output exceeded")
    if completed.returncode not in allowed:
        raise SmokeError("bounded command refused")
    return completed.stdout.strip()


def execute():
    token = "abs-installer-" + secrets.token_hex(6)
    root = Path(tempfile.mkdtemp(prefix=token + "-", dir="/dev/shm"))
    app = root / "app"; books = root / "books-archive"; podcasts = root / "podcasts-archive"
    for path in (app, books, podcasts): path.mkdir(mode=0o750)
    for name in ("config", "metadata", "audiobooks", "podcasts"):
        (app / name).mkdir(mode=0o750)
    env = os.environ.copy()
    env.update({
        "CONFIG_PATH": str(app / "config"), "METADATA_PATH": str(app / "metadata"),
        "AUDIOBOOKS_PATH": str(app / "audiobooks"), "PODCASTS_PATH": str(app / "podcasts"),
        "AUDIOBOOK_ARCHIVE_PATH": str(books), "PODCAST_ARCHIVE_PATH": str(podcasts),
        "TZ": "America/Chicago",
    })
    base = ["docker", "compose", "-f", str(PROJECT / "compose.yaml")]
    network_before = run(["docker", "network", "inspect", "wildstone-routing", "--format", "{{.Id}}"], allowed=(0, 1))
    created_network = not network_before
    homarr_fixture = HomarrFixture(); homarr = homarr_fixture.__enter__()
    key = root / "homarr.key"; key.write_text(TEST_API_KEY + "\n", encoding="utf-8"); key.chmod(0o600)
    try:
        existing = run(["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=audiobookshelf"])
        if existing:
            raise SmokeError("pre-existing Audiobookshelf project refused")
        command = [
            sys.executable, str(INSTALLER),
            "--app-root", str(app), "--audiobook-archive", str(books),
            "--podcast-archive", str(podcasts), "--url", "https://audiobooks.example.test",
            "--homarr-url", homarr.url, "--homarr-board", "Home", "--homarr-api-key-file", str(key),
            "--wait-timeout", "240",
        ]
        run(command, timeout=300)
        first = run(base + ["ps", "-q", "audiobookshelf"], env=env)
        if not first or "\n" in first:
            raise SmokeError("first installer container identity refused")
        first_record = json.loads(run(["docker", "inspect", first]))[0]
        first_started = first_record["State"]["StartedAt"]
        receipt = app / ".wildstone-audiobookshelf-homarr.json"
        receipt_identity = (receipt.stat().st_dev, receipt.stat().st_ino, receipt.stat().st_mtime_ns)
        sentinel = app / "metadata" / "installer-rerun-sentinel"
        sentinel.write_text("preserve", encoding="utf-8")
        run(command, timeout=300)
        second = run(base + ["ps", "-q", "audiobookshelf"], env=env)
        second_record = json.loads(run(["docker", "inspect", second]))[0]
        if (second != first or second_record["State"]["StartedAt"] != first_started
                or second_record["State"]["Health"]["Status"] != "healthy"
                or sentinel.read_text(encoding="utf-8") != "preserve"
                or receipt_identity != (receipt.stat().st_dev, receipt.stat().st_ino, receipt.stat().st_mtime_ns)
                or [path for path, _value in homarr.posts] != ["/api/apps", "/api/boards/items"]):
            raise SmokeError("installer rerun was not idempotent")
        return {"result": "pass", "container_id_preserved": True,
                "start_timestamp_preserved": True, "health": "healthy",
                "homarr_app_and_tile_idempotent": True, "receipt_identity_preserved": True,
                "cleanup": "pending"}
    finally:
        try:
            run(base + ["down", "--remove-orphans"], env=env, timeout=120, allowed=(0, 1))
        finally:
            homarr_fixture.__exit__(None, None, None)
            if created_network:
                observed = run(["docker", "network", "inspect", "wildstone-routing", "--format", "{{.Id}}"], allowed=(0, 1))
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
