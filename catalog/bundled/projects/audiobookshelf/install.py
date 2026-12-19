#!/usr/bin/env python3
"""Minimal, rerunnable Audiobookshelf installer."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, quote
from urllib.request import Request, urlopen


PROJECT_ROOT = Path(__file__).resolve().parent
COMPOSE_FILE = PROJECT_ROOT / "compose.yaml"
NETWORK = "wildstone-routing"
APP_DIRECTORIES = ("config", "metadata", "audiobooks", "podcasts")
MAX_OUTPUT = 16_384
MAX_HTTP_RESPONSE = 1_048_576
HOMARR_RECEIPT = ".wildstone-audiobookshelf-homarr.json"
INSTALL_CONFIG = ".wildstone-audiobookshelf.env"
COMPOSE_VARIABLES = ("CONFIG_PATH", "METADATA_PATH", "AUDIOBOOKS_PATH", "PODCASTS_PATH",
                     "AUDIOBOOK_ARCHIVE_PATH", "PODCAST_ARCHIVE_PATH", "TZ")
HOMARR_ICON_URL = "https://audiobookshelf.org/img/Logo.png"


class InstallerError(Exception):
    pass


class Result(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


def run_checked(argv, *, env=None, timeout=30, allowed=(0,)):
    try:
        completed = subprocess.run(
            argv,
            cwd=PROJECT_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise InstallerError("required command failed or timed out") from None
    if len(completed.stdout) + len(completed.stderr) > MAX_OUTPUT:
        raise InstallerError("required command produced too much output")
    if completed.returncode not in allowed:
        raise InstallerError("required command failed")
    return Result(completed.returncode, completed.stdout, completed.stderr)


def canonical_path(value: str, label: str) -> Path:
    if not value or not os.path.isabs(value) or os.path.normpath(value) != value:
        raise InstallerError(f"{label} must be a canonical absolute path")
    path = Path(value)
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if current.exists() or current.is_symlink():
            try:
                info = current.lstat()
            except OSError:
                raise InstallerError(f"{label} is unavailable") from None
            if stat.S_ISLNK(info.st_mode):
                raise InstallerError(f"{label} must not contain symlinks")
    return path


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Install the bundled Audiobookshelf project")
    parser.add_argument("--app-root", required=True)
    parser.add_argument("--audiobook-archive", required=True)
    parser.add_argument("--podcast-archive", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--host-id", required=True)
    parser.add_argument("--homarr-url", required=True)
    parser.add_argument("--homarr-board", required=True)
    parser.add_argument("--homarr-api-key-file", required=True)
    parser.add_argument("--timezone", default="America/Chicago")
    parser.add_argument("--wait-timeout", type=int, default=180)
    args = parser.parse_args(argv)
    if not 10 <= args.wait_timeout <= 900:
        parser.error("--wait-timeout must be between 10 and 900 seconds")
    parsed = urlsplit(args.url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
        parser.error("--url must be an HTTPS origin without credentials, query, or fragment")
    if re.fullmatch(r"host_[0-9a-f]{32}", args.host_id) is None:
        parser.error("--host-id is invalid")
    if not args.timezone or len(args.timezone) > 64 or any(ch.isspace() or ord(ch) < 33 or ord(ch) > 126 for ch in args.timezone):
        parser.error("--timezone is invalid")
    try: validate_homarr_url(args.homarr_url)
    except InstallerError as error: parser.error(str(error))
    if not args.homarr_board or len(args.homarr_board) > 128 or any(ord(ch) < 32 for ch in args.homarr_board):
        parser.error("--homarr-board is invalid")
    return args


def _overlap(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def validate_paths(args):
    app_root = canonical_path(args.app_root, "app root")
    book_archive = canonical_path(args.audiobook_archive, "audiobook archive")
    podcast_archive = canonical_path(args.podcast_archive, "podcast archive")
    if not app_root.is_dir():
        raise InstallerError("app root must already exist as a directory")
    for label, archive in (("audiobook archive", book_archive), ("podcast archive", podcast_archive)):
        if not archive.is_dir():
            raise InstallerError(f"{label} must already exist as a directory")
    repo_root = PROJECT_ROOT.parents[3]
    candidates = [app_root, book_archive, podcast_archive]
    if any(_overlap(left, right) for index, left in enumerate(candidates) for right in candidates[index + 1:]):
        raise InstallerError("application and archive roots must not overlap")
    if any(_overlap(path, PROJECT_ROOT) or _overlap(path, repo_root) for path in candidates):
        raise InstallerError("application and archive roots must be outside the project repository")
    return app_root, book_archive, podcast_archive


def installer_inputs(args, app_root, book_archive, podcast_archive):
    return {
        "appRoot": str(app_root),
        "audiobookArchive": str(book_archive),
        "podcastArchive": str(podcast_archive),
        "url": args.url.rstrip("/"),
        "timezone": args.timezone,
        "hostId": args.host_id,
        "homarrUrl": validate_homarr_url(args.homarr_url),
        "board": args.homarr_board,
    }


def _config_value(value, label):
    if type(value) is not str or re.fullmatch(r"[A-Za-z0-9_./:@+,-]+", value) is None:
        raise InstallerError(f"{label} cannot be represented in installer config")
    return value


def _input_roots(inputs):
    if "roots" in inputs: return inputs["roots"]
    return {name: str(Path(inputs["appRoot"]) / name) for name in APP_DIRECTORIES}


def installer_config_bytes(inputs):
    digest = _receipt_input_digest(inputs)
    values = (
        ("WILDSTONE_SCHEMA_VERSION", "2" if inputs.get("installationMode") == "basic" else "1"),
        ("WILDSTONE_INPUT_SHA256", digest),
        ("HOST_ID", inputs["hostId"]),
        ("CONFIG_PATH", _input_roots(inputs)["config"]),
        ("METADATA_PATH", _input_roots(inputs)["metadata"]),
        ("AUDIOBOOKS_PATH", _input_roots(inputs)["audiobooks"]),
        ("PODCASTS_PATH", _input_roots(inputs)["podcasts"]),
        ("AUDIOBOOK_ARCHIVE_PATH", inputs["audiobookArchive"]),
        ("PODCAST_ARCHIVE_PATH", inputs["podcastArchive"]),
        ("TZ", inputs["timezone"]),
        ("PUBLIC_URL", inputs["url"]),
        *(( ("HOMARR_URL", inputs["homarrUrl"]), ("HOMARR_BOARD", inputs["board"]) )
          if inputs.get("installationMode") != "basic" else ()),
    )
    return "".join(f"{key}={_config_value(value, key)}\n" for key, value in values).encode("ascii")


def ensure_installer_config(app_root, inputs, *, config_root=None, verify_only=False):
    state_root = Path(app_root) / "config" if config_root is None else Path(config_root)
    destination = state_root / INSTALL_CONFIG
    expected = installer_config_bytes(inputs)
    if destination.exists() or destination.is_symlink():
        try:
            fd = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                info = os.fstat(fd)
                chunks = []
                remaining = len(expected) + 1
                while remaining:
                    chunk = os.read(fd, remaining)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                observed = b"".join(chunks)
                stable = os.fstat(fd)
            finally:
                os.close(fd)
            entry = destination.lstat()
        except OSError:
            raise InstallerError("installer config is unavailable") from None
        identity = (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
                    info.st_uid, info.st_gid, info.st_mtime_ns, info.st_ctime_ns)
        if (identity != (stable.st_dev, stable.st_ino, stable.st_mode, stable.st_nlink,
                         stable.st_size, stable.st_uid, stable.st_gid,
                         stable.st_mtime_ns, stable.st_ctime_ns)
                or (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino)
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o640 or info.st_uid != 1000 or info.st_gid != 1000
                or observed != expected):
            raise InstallerError("existing installer config does not match requested inputs")
        return destination
    if verify_only: return destination
    temporary = state_root / (INSTALL_CONFIG + ".new")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            if os.write(fd, expected) != len(expected): raise OSError
            os.fsync(fd); os.fchmod(fd, 0o640); os.fchown(fd, 1000, 1000)
        finally: os.close(fd)
        os.replace(temporary, destination)
        directory_fd = os.open(state_root, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(directory_fd)
        finally: os.close(directory_fd)
    except OSError:
        try: temporary.unlink()
        except OSError: pass
        raise InstallerError("installer config could not be written") from None
    return destination


def compose_environment():
    env = os.environ.copy()
    for key in COMPOSE_VARIABLES:
        env.pop(key, None)
    return env


def prepare_directories(app_root: Path):
    paths = [app_root / name for name in APP_DIRECTORIES]
    missing = [path for path in paths if not path.exists() and not path.is_symlink()]
    if missing and os.geteuid() != 0:
        raise InstallerError("root is required to create Audiobookshelf directories")
    for path in paths:
        if path.is_symlink():
            raise InstallerError("application directories must not be symlinks")
        if path.exists():
            info = path.stat(follow_symlinks=False)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 1000 or info.st_gid != 1000
                    or stat.S_IMODE(info.st_mode) != 0o750):
                raise InstallerError("existing application directory has wrong owner or mode")
            continue
        path.mkdir(mode=0o750)
        os.chown(path, 1000, 1000)
        os.chmod(path, 0o750)
    return paths


def verify_health(env, expected_mounts, env_file=None, *, compose_base=None, docker_base=None, image=None, project=None):
    base = ["docker", "compose"]
    if env_file is not None: base += ["--env-file", str(env_file)]
    base += ["-f", str(COMPOSE_FILE)]
    if compose_base is not None: base = list(compose_base)
    container = run_checked(base + ["ps", "-q", "audiobookshelf"], env=env).stdout.strip()
    if not container or "\n" in container:
        raise InstallerError("Audiobookshelf container identity is unavailable")
    raw = run_checked(list(docker_base or ["docker"]) + ["inspect", container], env=env).stdout
    try:
        records = json.loads(raw)
        record = records[0]
        state = record["State"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        raise InstallerError("Audiobookshelf health evidence is invalid") from None
    if state.get("Status") != "running" or state.get("Health", {}).get("Status") != "healthy":
        raise InstallerError("Audiobookshelf did not become healthy")
    if image is not None and record.get("Config", {}).get("Image") != image:
        raise InstallerError("Audiobookshelf image differs from reviewed pin")
    if project is not None:
        labels = record.get("Config", {}).get("Labels", {})
        if (labels.get("com.docker.compose.project") != project or
                labels.get("com.docker.compose.service") != "audiobookshelf"):
            raise InstallerError("Audiobookshelf runtime ownership differs")
    observed = {}
    for mount in record.get("Mounts", []):
        if (type(mount) is not dict or mount.get("Type") != "bind"
                or type(mount.get("Source")) is not str or type(mount.get("Destination")) is not str
                or type(mount.get("RW")) is not bool):
            raise InstallerError("Audiobookshelf storage evidence is invalid")
        observed[mount["Destination"]] = (mount["Source"], mount["RW"])
    if observed != expected_mounts:
        raise InstallerError("active Audiobookshelf storage does not match requested paths")


def validate_homarr_url(value):
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
        raise InstallerError("Homarr URL must be an HTTPS origin")
    if parsed.scheme == "http":
        try: loopback = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError: loopback = parsed.hostname == "localhost"
        if not loopback:
            raise InstallerError("Homarr URL must use HTTPS except for loopback tests")
    return value.rstrip("/")


def read_api_key(path):
    path = canonical_path(str(path), "Homarr API key file")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600 or not 20 <= info.st_size <= 2048):
                raise OSError
            chunks = []
            remaining = info.st_size
            while remaining:
                chunk = os.read(fd, remaining)
                if not chunk:
                    raise OSError
                chunks.append(chunk); remaining -= len(chunk)
            if os.read(fd, 1):
                raise OSError
            after = os.fstat(fd)
            raw = b"".join(chunks)
        finally:
            os.close(fd)
    except OSError:
        raise InstallerError("Homarr API key file is unavailable") from None
    if ((info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_mode, after.st_nlink, after.st_size,
                after.st_mtime_ns, after.st_ctime_ns)
            or raw.count(b"\n") != 1 or not raw.endswith(b"\n")):
        raise InstallerError("Homarr API key file must be a private regular mode 0600 file")
    try: value = raw[:-1].decode("ascii")
    except UnicodeDecodeError: raise InstallerError("Homarr API key file is invalid") from None
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}\.[A-Za-z0-9_-]{16,1024}", value) is None:
        raise InstallerError("Homarr API key file is invalid")
    return value


def homarr_app_document(application_url):
    href = application_url.rstrip("/")
    return {"name": "Audiobooks", "description": "Audiobookshelf", "iconUrl": HOMARR_ICON_URL,
            "href": href, "pingUrl": href, "dockerContainer": None}


def _homarr_request(base_url, header_value, method, path, body=None):
    raw = None if body is None else json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    request = Request(base_url + path, data=raw, method=method,
                      headers={"ApiKey": header_value, "Accept": "application/json",
                               "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=15) as response:
            payload = response.read(MAX_HTTP_RESPONSE + 1)
            if len(payload) > MAX_HTTP_RESPONSE: raise InstallerError("Homarr response exceeded limit")
    except HTTPError as error:
        error.close()
        raise InstallerError("Homarr request failed") from None
    except (URLError, OSError, TimeoutError):
        raise InstallerError("Homarr request failed") from None
    try: return json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise InstallerError("Homarr response was invalid") from None


def _homarr_list(value, label):
    if type(value) is list and all(type(item) is dict for item in value): return value
    if type(value) is dict and type(value.get("data")) is list and all(type(item) is dict for item in value["data"]):
        return value["data"]
    raise InstallerError(f"Homarr {label} response was invalid")


def _object_id(value, label):
    if type(value) is not dict: raise InstallerError(f"Homarr {label} response was invalid")
    identifier = value.get("id", value.get(label + "Id"))
    if type(identifier) is not str or not identifier or len(identifier) > 256:
        raise InstallerError(f"Homarr {label} response was invalid")
    return identifier


def _write_receipt(app_root, value, *, config_root=None):
    state_root = Path(app_root) / "config" if config_root is None else Path(config_root)
    destination = state_root / HOMARR_RECEIPT
    if destination.is_symlink(): raise InstallerError("Homarr receipt is invalid")
    if destination.exists():
        info = destination.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o640 or info.st_uid != 1000 or info.st_gid != 1000:
            raise InstallerError("Homarr receipt is invalid")
    raw = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    temporary = state_root / (HOMARR_RECEIPT + ".new")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            if os.write(fd, raw) != len(raw): raise OSError
            os.fsync(fd); os.fchmod(fd, 0o640); os.fchown(fd, 1000, 1000)
        finally: os.close(fd)
        os.replace(temporary, destination)
        directory_fd = os.open(state_root, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(directory_fd)
        finally: os.close(directory_fd)
    except OSError:
        try: temporary.unlink()
        except OSError: pass
        raise InstallerError("Homarr receipt could not be written") from None


def _read_receipt(app_root, *, config_root=None):
    path = (Path(app_root) / "config" if config_root is None else Path(config_root)) / HOMARR_RECEIPT
    if not path.exists() and not path.is_symlink(): return None
    try:
        info = path.lstat(); raw = path.read_bytes(); value = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise InstallerError("Homarr receipt is invalid") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o640
            or info.st_uid != 1000 or info.st_gid != 1000 or len(raw) > 4096
            or type(value) is not dict
            or set(value) != {"schemaVersion", "phase", "homarrUrl", "boardId", "appId", "itemId", "installerInputSha256"}
            or value["schemaVersion"] != 2 or value["phase"] not in {"prepared", "complete"}
            or any(type(value[key]) is not str or not value[key] for key in ("homarrUrl", "boardId", "appId"))
            or (value["phase"] == "prepared" and value["itemId"] is not None)
            or (value["phase"] == "complete" and (type(value["itemId"]) is not str or not value["itemId"]))
            or type(value["installerInputSha256"]) is not str
            or re.fullmatch(r"[0-9a-f]{64}", value["installerInputSha256"]) is None):
        raise InstallerError("Homarr receipt is invalid")
    return value


def _receipt_input_digest(inputs):
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _verify_receipt_inputs(app_root, homarr_url, inputs, *, config_root=None):
    base_url = validate_homarr_url(homarr_url)
    digest = _receipt_input_digest(inputs)
    previous = _read_receipt(app_root, config_root=config_root)
    if previous is not None and (previous["homarrUrl"] != base_url
                                 or previous["installerInputSha256"] != digest):
        raise InstallerError("Homarr receipt does not match installer inputs")
    return previous


def verify_homarr_item(base_url, header_value, receipt):
    # Homarr v2.15.0 board.getItems is a supported API-key authenticated GET
    # query (no invented REST item-list endpoint). Filter by exact board + item.
    query = quote(json.dumps({"json": {"boardId": receipt["boardId"],
        "itemId": receipt["itemId"], "limit": 1}}, separators=(",", ":")), safe="")
    response = _homarr_request(base_url, header_value, "GET",
        "/api/trpc/board.getItems?input=" + query)
    try:
        page = response["result"]["data"]["json"]
        items = page["items"]
        if (page["nextCursor"] is not None or type(items) is not list or len(items) != 1
                or items[0].get("id") != receipt["itemId"]
                or items[0].get("boardId") != receipt["boardId"]
                or items[0].get("kind") != "app"
                or items[0].get("options", {}).get("appId") != receipt["appId"]):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise InstallerError("Homarr selected-board item read-back differs") from None


def configure_homarr(app_root, homarr_url, board_name, key_file, inputs, *, config_root=None, credential_provider=None, verify_only=False):
    base_url = validate_homarr_url(homarr_url)
    digest = _receipt_input_digest(inputs)
    previous = _verify_receipt_inputs(app_root, homarr_url, inputs, config_root=config_root)
    if previous is not None and previous["phase"] == "prepared":
        raise InstallerError("Homarr board item outcome is unknown; manual recovery required")
    header_value = read_api_key(key_file) if credential_provider is None else credential_provider()
    boards = _homarr_list(_homarr_request(base_url, header_value, "GET", "/api/boards"), "boards")
    matches = [board for board in boards if board.get("name") == board_name]
    if len(matches) != 1: raise InstallerError("Homarr board name is missing or ambiguous")
    board_id = _object_id(matches[0], "board")
    if previous is not None and previous["boardId"] != board_id:
        raise InstallerError("Homarr receipt no longer matches the selected board")
    expected = homarr_app_document(inputs["url"])
    apps = _homarr_list(_homarr_request(base_url, header_value, "GET", "/api/apps"), "apps")
    named = [app for app in apps if app.get("name") == "Audiobooks"]
    if len(named) > 1: raise InstallerError("Homarr Audiobooks app is ambiguous")
    if named:
        if any(named[0].get(key) != value for key, value in expected.items()):
            raise InstallerError("Homarr Audiobooks app does not match reviewed settings")
        if previous is None:
            raise InstallerError("Homarr existing app has no installer receipt; manual recovery required")
        app_id = _object_id(named[0], "app")
    else:
        if previous is not None:
            raise InstallerError("Homarr receipt app is missing")
        if verify_only: raise InstallerError("Homarr completion receipt is missing")
        app_id = _object_id(_homarr_request(base_url, header_value, "POST", "/api/apps", expected), "app")
    if previous is not None:
        if previous["appId"] != app_id:
            raise InstallerError("Homarr receipt no longer matches the Audiobooks app")
        verify_homarr_item(base_url, header_value, previous)
        return previous
    prepared = {"schemaVersion": 2, "phase": "prepared", "homarrUrl": base_url,
                "boardId": board_id, "appId": app_id, "itemId": None,
                "installerInputSha256": digest}
    _write_receipt(Path(app_root), prepared, config_root=config_root)
    item_id = _object_id(_homarr_request(base_url, header_value, "POST", "/api/boards/items", {
        "boardId": board_id, "kind": "app", "options": {"appId": app_id},
        "size": {"width": 2, "height": 2}, "integrationIds": [],
    }), "item")
    complete = dict(prepared, phase="complete", itemId=item_id)
    _write_receipt(Path(app_root), complete, config_root=config_root)
    # Re-read app and selected-board item through supported GET APIs.
    return configure_homarr(app_root, homarr_url, board_name, key_file, inputs,
        config_root=config_root, credential_provider=credential_provider, verify_only=True)


def install(args):
    app_root, book_archive, podcast_archive = validate_paths(args)
    inputs = installer_inputs(args, app_root, book_archive, podcast_archive)
    previous = _verify_receipt_inputs(app_root, args.homarr_url, inputs)
    if previous is not None and previous["phase"] == "prepared":
        raise InstallerError("Homarr onboarding failed: Homarr board item outcome is unknown; manual recovery required")
    ensure_installer_config(app_root, inputs, verify_only=True)
    # External routing is reviewed infrastructure, never installer-owned.
    network = run_checked(["docker", "network", "inspect", NETWORK], allowed=(0, 1))
    if network.returncode != 0:
        raise InstallerError("required external network must already exist")
    paths = prepare_directories(app_root)
    config = ensure_installer_config(app_root, inputs)
    env = compose_environment()
    base = ["docker", "compose", "--env-file", str(config), "-f", str(COMPOSE_FILE)]
    run_checked(["docker", "version"])
    run_checked(["docker", "compose", "version"])
    run_checked(base + ["config"], env=env)
    run_checked(base + ["up", "-d", "--wait", "--wait-timeout", str(args.wait_timeout)],
                env=env, timeout=args.wait_timeout + 30)
    expected_mounts = {
        "/config": (str(paths[0]), True),
        "/metadata": (str(paths[1]), True),
        "/audiobooks": (str(paths[2]), True),
        "/podcasts": (str(paths[3]), True),
        "/archives/audiobooks": (str(book_archive), False),
        "/archives/podcasts": (str(podcast_archive), False),
    }
    verify_health(env, expected_mounts, config)
    try:
        configure_homarr(app_root, args.homarr_url, args.homarr_board,
                         canonical_path(args.homarr_api_key_file, "Homarr API key file"), inputs)
    except InstallerError as error:
        raise InstallerError("Homarr onboarding failed: " + str(error)) from None
    print(f"Audiobookshelf is healthy: {args.url.rstrip('/')}/")
    print("Back up these application-owned roots:")
    for path in paths:
        print(f"- {path}")
    print(f"Installer state is backed up inside: {paths[0]}")
    print(f"Archives are externally managed and not included: {book_archive}, {podcast_archive}")


class PublishedAdapter:
    """Checked-in backend adapter; roots need not share an application parent.

    The operation owns approval, storage policy and lock. This adapter owns ABS
    configuration, Compose invocation, health/mount checks and Homarr receipts.
    """
    def __init__(self, project_directory, roots, options, host_id, model,
                 docker_base, compose_executable, environment, credential_provider, *, basic=False):
        self.basic = basic
        self.project = canonical_path(str(project_directory), "published project")
        if not self.project.is_dir(): raise InstallerError("published project missing")
        self.roots = {key: canonical_path(value, "storage") for key, value in roots.items()}
        if set(self.roots) != {*APP_DIRECTORIES, "audiobook-archive", "podcast-archive"}:
            raise InstallerError("storage selection differs")
        values = list(self.roots.values())
        # Published projects are canonical <repository>/projects/<application>.
        # Retain standalone repository separation for every explicit root too.
        if any(_overlap(path, repository) for path in values
               for repository in (self.project.parent.parent, PROJECT_ROOT.parents[3])):
            raise InstallerError("application and archive roots must be outside the project repository")
        if any(_overlap(a, b) for i, a in enumerate(values) for b in values[i + 1:]):
            raise InstallerError("storage roots overlap")
        for name, path in self.roots.items():
            if name in APP_DIRECTORIES:
                if not path.parent.is_dir(): raise InstallerError("storage parent missing")
                if path.exists():
                    info = path.lstat()
                    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 1000 or info.st_gid != 1000
                            or stat.S_IMODE(info.st_mode) != 0o750):
                        raise InstallerError("existing application directory has wrong owner or mode")
            elif not path.is_dir(): raise InstallerError("archive missing")
        self.config_root = self.roots["config"]
        self.inputs = {"audiobookArchive": str(self.roots["audiobook-archive"]),
            "podcastArchive": str(self.roots["podcast-archive"]), "url": options["application_origin"],
            "timezone": options["timezone"], "hostId": host_id}
        if basic:
            self.inputs["installationMode"] = "basic"
        else:
            self.inputs.update(homarrUrl=options["homarr_origin"], board=options["homarr_board"])
        parent = self.config_root.parent
        if all(self.roots[name] == parent / name for name in APP_DIRECTORIES):
            self.inputs["appRoot"] = str(parent)  # exact legacy bytes/digest, not a common-parent guess
        else:
            self.inputs["roots"] = {name: str(self.roots[name]) for name in APP_DIRECTORIES}
        self.model = model
        if set(model["services"]) != {"audiobookshelf"}:
            raise InstallerError("unsupported Audiobookshelf model")
        self.image = model["services"]["audiobookshelf"]["image"]
        if re.fullmatch(r"[a-z0-9][a-z0-9._:/-]+@sha256:[0-9a-f]{64}", self.image) is None:
            raise InstallerError("image is not pinned")
        self.environment = environment
        self.docker = list(docker_base)
        self.provider = credential_provider
        self.config = self.config_root / INSTALL_CONFIG
        self.compose = [compose_executable, "--env-file", str(self.config),
            "--project-directory", str(self.project), "--project-name", self.project.name,
            "-f", str(self.project / "compose.yaml")]

    def review(self):
        expected = installer_config_bytes(self.inputs)
        for name in (INSTALL_CONFIG, HOMARR_RECEIPT):
            partial = self.config_root / (name + ".new")
            if partial.exists() or partial.is_symlink():
                raise InstallerError("interrupted installer state requires manual recovery")
        ensure_installer_config(self.config_root, self.inputs, config_root=self.config_root, verify_only=True)
        if self.basic:
            # Do not adopt or reinterpret historical integration evidence.
            previous = self.config_root / HOMARR_RECEIPT
            if previous.exists() or previous.is_symlink():
                raise InstallerError("existing integration state requires manual recovery")
            files = []
            if self.config.exists():
                info = self.config.lstat()
                files.append({"path": str(self.config), "sha256": hashlib.sha256(self.config.read_bytes()).hexdigest(),
                              "mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid, "gid": info.st_gid})
            else:
                files.append({"path": str(self.config), "state": "absent"})
            return {"config": {"path": str(self.config), "content": expected.decode("ascii"),
                               "sha256": hashlib.sha256(expected).hexdigest(), "mode": "0640", "uid": 1000, "gid": 1000},
                    "existing_files": files,
                    "runtime_effect": "pinned image pull; compose up -d --wait; exact health and mount read-back",
                    "manual_setup": "pending; native first-run accounts, libraries and integrations are operator work"}
        header_value = self.provider()
        if type(header_value) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,128}\.[A-Za-z0-9_-]{16,1024}", header_value) is None:
            raise InstallerError("server-side credential provider refused")
        receipt = _verify_receipt_inputs(self.config_root, self.inputs["homarrUrl"], self.inputs,
                                         config_root=self.config_root)
        if receipt is not None and receipt["phase"] != "complete":
            raise InstallerError("Homarr outcome unknown")
        base_url = self.inputs["homarrUrl"]
        boards = _homarr_list(_homarr_request(base_url, header_value, "GET", "/api/boards"), "boards")
        selected = [board for board in boards if board.get("name") == self.inputs["board"]]
        if len(selected) != 1: raise InstallerError("Homarr board missing or ambiguous")
        board_id = _object_id(selected[0], "board")
        app_document = homarr_app_document(self.inputs["url"])
        apps = _homarr_list(_homarr_request(base_url, header_value, "GET", "/api/apps"), "apps")
        named = [app for app in apps if app.get("name") == app_document["name"]]
        if receipt is None:
            if named: raise InstallerError("Homarr app without installer receipt requires manual recovery")
        else:
            if (receipt["boardId"] != board_id or len(named) != 1
                    or _object_id(named[0], "app") != receipt["appId"]
                    or any(named[0].get(k) != v for k, v in app_document.items())):
                raise InstallerError("Homarr state differs from installer receipt")
            verify_homarr_item(base_url, header_value, receipt)
        homarr = {"board_id": board_id, "app": app_document,
                  "existing_app_id": None if receipt is None else receipt["appId"],
                  "existing_item_id": None if receipt is None else receipt["itemId"],
                  "app_id_source": "created-app-response" if receipt is None else "complete-receipt",
                  "item": {"boardId": board_id, "kind": "app", "options": {"appId": None if receipt is None else receipt["appId"]},
                           "size": {"width": 2, "height": 2}, "integrationIds": []}}
        files = []
        for path in (self.config, self.config_root / HOMARR_RECEIPT):
            if path.exists() or path.is_symlink():
                info = path.lstat()
                files.append({"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                              "mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid, "gid": info.st_gid})
            else: files.append({"path": str(path), "state": "absent"})
        return {"config": {"path": str(self.config), "content": expected.decode("ascii"),
                           "sha256": hashlib.sha256(expected).hexdigest(), "mode": "0640", "uid": 1000, "gid": 1000},
                "existing_files": files, "homarr_receipt": receipt, "homarr": homarr,
                "runtime_effect": "pinned image pull; compose up -d --wait; exact health and mount read-back",
                "homarr_effect": "ensure reviewed app and selected-board item; supported GET read-back"}

    def verify(self):
        if not self.config.is_file(): raise InstallerError("durable installer config missing")
        self.review()
        verify_health(self.environment, {v["target"]: (v["source"], not v.get("read_only", False))
            for v in self.model["services"]["audiobookshelf"]["volumes"]},
            compose_base=self.compose, docker_base=self.docker, image=self.image, project=self.project.name)
        if self.basic: return None
        return configure_homarr(self.config_root, self.inputs["homarrUrl"], self.inputs["board"], None,
            self.inputs, config_root=self.config_root, credential_provider=self.provider, verify_only=True)

    def deploy(self, checkpoint):
        # Recheck required external network BEFORE any application storage write.
        run_checked(self.docker + ["network", "inspect", NETWORK], env=self.environment)
        self.review()
        checkpoint("directories")
        for name in APP_DIRECTORIES:
            path = self.roots[name]
            if not path.exists():
                path.mkdir(mode=0o750)
                info = path.lstat()
                if (info.st_uid, info.st_gid) != (1000, 1000): os.chown(path, 1000, 1000)
                os.chmod(path, 0o750)
                fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try: os.fsync(fd)
                finally: os.close(fd)
        checkpoint("configuration")
        ensure_installer_config(self.config_root, self.inputs, config_root=self.config_root)
        actual = json.loads(run_checked(self.compose + ["config", "--format", "json"], env=self.environment).stdout)
        # Compose 2.40.3 omits explicit false from normalized bind objects.
        # Source declarations are already bound by publication's full renderer;
        # restore ONLY this documented omission, never true or other options.
        for service in actual.get("services", {}).values():
            for volume in service.get("volumes", []):
                if volume.get("type") == "bind" and volume.get("bind") == {}:
                    volume["bind"] = {"create_host_path": False}
        if actual != self.model: raise InstallerError("published Compose differs from approved model")
        checkpoint("compose")
        run_checked(self.compose + ["up", "-d", "--wait", "--wait-timeout", "180"],
                    env=self.environment, timeout=210)
        verify_health(self.environment, {v["target"]: (v["source"], not v.get("read_only", False))
            for v in self.model["services"]["audiobookshelf"]["volumes"]},
            compose_base=self.compose, docker_base=self.docker, image=self.image, project=self.project.name)
        if not self.basic:
            checkpoint("homarr")
            configure_homarr(self.config_root, self.inputs["homarrUrl"], self.inputs["board"], None,
                self.inputs, config_root=self.config_root, credential_provider=self.provider)
        checkpoint("verification")
        return self.verify()


def main(argv=None):
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
        install(args)
        return 0
    except InstallerError as error:
        print(f"audiobookshelf installer: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
