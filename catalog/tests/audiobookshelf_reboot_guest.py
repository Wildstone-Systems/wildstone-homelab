#!/usr/bin/env python3
"""Audiobookshelf API-only seed and reboot verification guest."""
import hashlib
import http.client
import http.server
import json
import math
import os
from pathlib import Path
import secrets
import stat
import sys
import threading
import time

PORT = 18080
CRED = Path("/var/lib/wildstone/qualification.json")
STAGE = Path("/var/lib/wildstone/api-stage")
FIXTURE = Path("/home/wildstone/fixture.wav")
MAX_BODY = 1024 * 1024


def mark(value):
    STAGE.write_text(value, encoding="ascii")


def req(method, path, payload=None, token=None, allowed=(200, 201), raw=False):
    connection = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    body = None
    headers = {"Host": "audiobookshelf.reboot.invalid", "Connection": "close"}
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":"))
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    connection.request(method, path, body=body, headers=headers)
    response = connection.getresponse()
    data = response.read(MAX_BODY + 1)
    status = response.status
    connection.close()
    if status not in allowed or len(data) > MAX_BODY:
        raise RuntimeError("api refused")
    if raw or not data or data == b"OK":
        return {}
    try:
        return json.loads(data)
    except json.JSONDecodeError:
        if method in ("POST", "PATCH"):
            return {}
        raise


def multipart(path, token, fields, source):
    boundary = "wildstone-" + secrets.token_hex(16)
    parts = []
    for name, value in fields:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    data = source.read_bytes()
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="0"; filename="fixture.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode()
        + data + b"\r\n" + f"--{boundary}--\r\n".encode()
    )
    body = b"".join(parts)
    if len(body) > MAX_BODY:
        raise RuntimeError("multipart refused")
    connection = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    connection.request("POST", path, body=body, headers={
        "Host": "audiobookshelf.reboot.invalid", "Connection": "close",
        "Authorization": "Bearer " + token,
        "Content-Type": "multipart/form-data; boundary=" + boundary,
    })
    response = connection.getresponse()
    response.read(MAX_BODY + 1)
    status = response.status
    connection.close()
    if status != 200:
        raise RuntimeError("multipart refused")


def ready():
    mark("ready")
    end = time.monotonic() + 240
    while time.monotonic() < end:
        try:
            req("GET", "/healthcheck", allowed=(200,))
            status = req("GET", "/status")
            if status.get("serverVersion") == "2.38.0":
                return status
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError("readiness refused")


def login(credentials):
    mark("login")
    document = req("POST", "/login", {"username": credentials["username"], "password": credentials["password"]})
    token = document.get("user", {}).get("token")
    if type(token) is not str or not token:
        raise RuntimeError("login refused")
    return token


def wait_item(token, library_id):
    end = time.monotonic() + 120
    while time.monotonic() < end:
        document = req("GET", f"/api/libraries/{library_id}/items?limit=10", token=token)
        items = document.get("results") or document.get("libraryItems")
        if type(items) is list and len(items) == 1 and type(items[0]) is dict:
            return items[0]
        time.sleep(2)
    raise RuntimeError("item refused")


def file_hash(path, prefix, stage=None):
    if type(path) is not str or not path.startswith(prefix) or ".." in Path(path).parts:
        raise RuntimeError("file path refused")
    if stage:
        mark(stage + "-host")
    host = Path("/var/lib/wildstone") / Path(path).relative_to("/")
    info = host.stat(follow_symlinks=False)
    if stage:
        mark(stage + "-stat")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_uid, info.st_gid) != (1000, 1000) or stat.S_IMODE(info.st_mode) & 0o002:
        raise RuntimeError("file identity refused")
    if stage:
        mark(stage + "-identity")
    return hashlib.sha256(host.read_bytes()).hexdigest()


class FixtureServer:
    def __init__(self, gateway):
        fixture = self
        self.gateway = gateway

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/episode.wav":
                    body, content_type = FIXTURE.read_bytes(), "audio/wav"
                elif self.path == "/feed.xml":
                    episode = f"http://{fixture.gateway}:{fixture.port}/episode.wav"
                    body = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<rss version="2.0"><channel><title>Qualification Podcast</title>'
                        '<description>Reboot fixture</description><link>https://example.invalid/</link>'
                        '<item><guid>reboot-episode-1</guid><title>Qualification Episode</title>'
                        '<description>Reboot fixture</description><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate>'
                        f'<enclosure url="{episode}" length="{len(FIXTURE.read_bytes())}" type="audio/wav" />'
                        '</item></channel></rss>'
                    ).encode()
                    content_type = "application/rss+xml"
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *_args):
                return

        self.server = http.server.ThreadingHTTPServer((gateway, 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        if self.thread.is_alive():
            raise RuntimeError("fixture cleanup refused")


def observe(credentials, create):
    ready()
    token = login(credentials)
    mark("libraries")
    libraries = req("GET", "/api/libraries", token=token).get("libraries")
    if create:
        if libraries != []:
            raise RuntimeError("fresh libraries refused")
        book_library = req("POST", "/api/libraries", {
            "name": "Qualification Audiobooks", "folders": [{"fullPath": "/audiobooks"}],
            "icon": "audiobookshelf", "mediaType": "book", "provider": "audible",
            "settings": {"disableWatcher": True, "autoScanCronExpression": None},
        }, token)
        folder = book_library["folders"][0]["id"]
        uploader_password = secrets.token_hex(24)
        created = req("POST", "/api/users", {
            "username": "qualification-uploader", "password": uploader_password, "type": "user",
            "isActive": True, "isLocked": False,
            "permissions": {"download": True, "update": False, "delete": False, "upload": True,
                            "accessAllLibraries": True, "accessAllTags": True, "accessExplicitContent": True},
            "librariesAccessible": [], "itemTagsAccessible": [],
        }, token)
        user = created.get("user") if type(created.get("user")) is dict else created
        uploader_token = user.get("token")
        if type(uploader_token) is not str or user.get("permissions", {}).get("upload") is not True or user.get("permissions", {}).get("delete") is not False:
            raise RuntimeError("uploader refused")
        mark("upload")
        multipart("/api/upload", uploader_token, (
            ("title", "Qualification Book"), ("author", "Wildstone Fixture"),
            ("library", book_library["id"]), ("folder", folder),
        ), FIXTURE)
        mark("scan-request")
        req("POST", "/api/libraries/" + book_library["id"] + "/scan", token=token)
    else:
        if type(libraries) is not list or len(libraries) != 2:
            raise RuntimeError("library refused")
        books = [library for library in libraries if library.get("mediaType") == "book"]
        if len(books) != 1:
            raise RuntimeError("book library refused")
        book_library = books[0]
    mark("scan-wait")
    book = wait_item(token, book_library["id"])
    mark("book-file")
    detail = req("GET", "/api/items/" + book["id"], token=token)
    mark("book-detail")
    audio_files = detail.get("media", {}).get("audioFiles")
    if type(audio_files) is list and len(audio_files) == 1 and type(audio_files[0]) is dict:
        book_path = audio_files[0].get("metadata", {}).get("path")
    else:
        library_files = detail.get("libraryFiles")
        audio_entries = [entry for entry in library_files if type(entry) is dict and entry.get("fileType") == "audio"] if type(library_files) is list else []
        if len(audio_entries) != 1:
            raise RuntimeError("book audio inventory refused")
        book_path = audio_entries[0].get("metadata", {}).get("path")
    mark("book-path")
    book_hash = file_hash(book_path, "/audiobooks/", "book")
    duration = float(book.get("media", {}).get("duration") or book.get("duration") or 2.0)
    if create:
        mark("playback")
        play = req("POST", "/api/items/" + book["id"] + "/play", {
            "deviceInfo": {"clientName": "Wildstone qualification", "clientVersion": "1"},
            "supportedMimeTypes": ["audio/wav", "audio/x-wav"],
        }, token)
        tracks = play.get("audioTracks")
        if type(tracks) is not list or not tracks:
            raise RuntimeError("playback refused")
        req("GET", tracks[0]["contentUrl"], token=token, allowed=(200, 206), raw=True)
        req("PATCH", "/api/me/progress/" + book["id"], {
            "duration": duration, "progress": 0.5, "currentTime": duration / 2, "isFinished": False,
        }, token)
        gateway = os.environ.get("WILDSTONE_FIXTURE_GATEWAY")
        if not gateway:
            raise RuntimeError("fixture gateway refused")
        with FixtureServer(gateway) as server:
            feed_url = f"http://{gateway}:{server.port}/feed.xml"
            feed = req("POST", "/api/podcasts/feed", {"rssFeed": feed_url}, token)
            episode = feed.get("podcast", {}).get("episodes", [None])[0]
            podcast_library = req("POST", "/api/libraries", {
                "name": "Qualification Podcasts", "folders": [{"fullPath": "/podcasts"}],
                "icon": "podcast", "mediaType": "podcast", "provider": "itunes",
                "settings": {"disableWatcher": True, "autoScanCronExpression": None},
            }, token)
            podcast = req("POST", "/api/podcasts", {
                "libraryId": podcast_library["id"], "folderId": podcast_library["folders"][0]["id"],
                "path": "/podcasts/Qualification Podcast",
                "media": {"metadata": {"title": "Qualification Podcast", "author": "Wildstone Fixture",
                                       "description": "Reboot fixture", "feedUrl": feed_url, "explicit": False}},
            }, token)
            req("POST", "/api/podcasts/" + podcast["id"] + "/download-episodes", [episode], token)
            end = time.monotonic() + 120
            while time.monotonic() < end:
                current = req("GET", "/api/items/" + podcast["id"] + "?expanded=1", token=token)
                episodes = current.get("media", {}).get("episodes")
                if type(episodes) is list and len(episodes) == 1 and type(episodes[0].get("audioFile")) is dict:
                    podcast_hash = file_hash(episodes[0]["audioFile"]["metadata"]["path"], "/podcasts/")
                    break
                time.sleep(2)
            else:
                raise RuntimeError("podcast refused")
    else:
        podcast_library_id = credentials["podcast_library_id"]
        podcast_id = credentials["podcast_id"]
        current = req("GET", "/api/items/" + podcast_id + "?expanded=1", token=token)
        episodes = current.get("media", {}).get("episodes")
        if type(episodes) is not list or len(episodes) != 1:
            raise RuntimeError("podcast refused")
        podcast_hash = file_hash(episodes[0]["audioFile"]["metadata"]["path"], "/podcasts/")
        if podcast_hash != credentials["podcast_hash"]:
            raise RuntimeError("podcast hash refused")
        podcast_library = {"id": podcast_library_id}
        podcast = {"id": podcast_id}
    mark("progress")
    progress = req("GET", "/api/me/progress/" + book["id"], token=token).get("progress")
    if type(progress) not in (int, float) or not math.isfinite(progress) or abs(progress - 0.5) > 0.02:
        raise RuntimeError("progress refused")
    users = req("GET", "/api/users", token=token).get("users")
    if type(users) is not list or len(users) != 2:
        raise RuntimeError("users refused")
    result = {
        "users": 2, "libraries": 2, "items": 2, "progress": progress,
        "library_id": book_library["id"], "item_id": book["id"], "book_hash": book_hash,
        "podcast_library_id": podcast_library["id"], "podcast_id": podcast["id"], "podcast_hash": podcast_hash,
    }
    if not create:
        for key in ("library_id", "item_id", "book_hash", "podcast_library_id", "podcast_id", "podcast_hash"):
            if result[key] != credentials[key]:
                raise RuntimeError("identity refused")
    return result


def main():
    mode = sys.argv[1] if len(sys.argv) == 2 else ""
    if mode == "seed":
        mark("initialization")
        status = ready()
        if status.get("isInit") is not False:
            raise RuntimeError("initialization refused")
        credentials = {"username": "qualification-root", "password": secrets.token_hex(24)}
        req("POST", "/init", {"newRoot": credentials})
        result = observe(credentials, True)
        credentials.update(result)
        CRED.write_text(json.dumps(credentials, separators=(",", ":")), encoding="utf-8")
        CRED.chmod(0o600)
    elif mode == "verify":
        mark("verify-load")
        credentials = json.loads(CRED.read_text(encoding="utf-8"))
        result = observe(credentials, False)
    else:
        raise RuntimeError("mode refused")
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
