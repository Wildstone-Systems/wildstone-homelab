"""Bounded, approval-gated Homarr v2.15.0 foundation onboarding.

``fetch(path, method=..., value=...)`` is a private same-origin browser/session
transport returning {status, body}, with cookies held in memory. ``authenticate``
completes first-owner OIDC in that SAME session after the initial group claim.
No passwords/tokens are accepted in argv, environment, receipts or reports.
"""
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path
from urllib.parse import quote

ROUTES = frozenset({"https://wildstone.home.arpa", "https://auth.wildstone.home.arpa", "https://arcane.wildstone.home.arpa"})
LINKS = (("Arcane", "https://arcane.wildstone.home.arpa"), ("Authelia", "https://auth.wildstone.home.arpa"))
ICON = "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/svg/docker.svg"


class RecoveryRequired(RuntimeError):
    """Stop without automatic replay or destructive compensation."""


class Onboarding:
    def __init__(self, fetch, receipt: Path, first_owner: str):
        self.fetch = fetch
        self.receipt = Path(receipt)
        self.first_owner = first_owner

    def _http(self, path, *, method="GET", value=None):
        response = self.fetch(path, method=method, value=value)
        if response["status"] != 200:
            raise RecoveryRequired("Homarr request refused; recovery required")
        body = response["body"]
        if not isinstance(body, str) or len(body) > 2 * 1024 * 1024:
            raise RecoveryRequired("Homarr response exceeds bound")
        return json.loads(body)

    def _rpc(self, procedure, data=None, *, write=False):
        path = "/api/trpc/" + procedure
        if write:
            result = self._http(path, method="POST", value={"json": data})
        else:
            if data is not None:
                path += "?input=" + quote(json.dumps({"json": data}), safe="")
            result = self._http(path)
        return result["result"]["data"]["json"]

    def _load(self):
        parent = self.receipt.parent.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or stat.S_IMODE(parent.st_mode) != 0o700
                or parent.st_uid != os.geteuid()):
            raise RecoveryRequired("Private receipt directory required")
        try:
            fd = os.open(self.receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if self.receipt.is_symlink():
                raise RecoveryRequired("Unsafe receipt") from None
            return None
        with os.fdopen(fd, encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.geteuid() or info.st_nlink != 1):
                raise RecoveryRequired("Unsafe receipt")
            document = json.load(stream)
            if not isinstance(document, dict) or document.get("state") not in {"pending", "complete"}:
                raise RecoveryRequired("Invalid receipt")
            if document["state"] == "complete":
                digest = document.get("digest")
                if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                    raise RecoveryRequired("Invalid receipt digest")
            return document

    def _save(self, document):
        temporary = None
        try:
            if document["state"] == "pending":
                fd = os.open(self.receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            else:
                fd, temporary = tempfile.mkstemp(prefix=".homarr-onboarding-", dir=self.receipt.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(document, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            if temporary is not None:
                os.replace(temporary, self.receipt)
            directory = os.open(self.receipt.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _digest(snapshot):
        return hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def _snapshot(self):
        catalog = self._rpc("board.getAllBoards")
        boards = []
        for name in ("household", "administration"):
            board = self._named(catalog, name)
            page = self._rpc("board.getItems", {"boardId": board["id"], "limit": 50})
            if page["nextCursor"] is not None:
                raise RecoveryRequired("Unexpected foundation item count")
            boards.append({"id": board["id"], "name": board["name"], "isPublic": board["isPublic"],
                           "creatorId": (board["creator"] or {}).get("id"), "items": page["items"]})
        return {"boards": boards, "apps": self._rpc("app.selectable"),
                "acls": [self._rpc("board.getBoardPermissions", {"id": b["id"]}) for b in boards]}

    def _verify(self, snapshot, user, everyone, owners):
        household, administration = snapshot["boards"]
        if (household["name"], administration["name"]) != ("household", "administration"):
            raise RecoveryRequired("Unexpected boards")
        if any(b["isPublic"] is not False or b["creatorId"] != user["id"] for b in snapshot["boards"]):
            raise RecoveryRequired("Unexpected board authority")
        if household["items"]:
            raise RecoveryRequired("Household must not contain administrator links")
        apps = snapshot["apps"]
        if len(apps) != len(LINKS) or sorted((a["name"], a["href"]) for a in apps) != sorted(LINKS):
            raise RecoveryRequired("Unexpected foundation links")
        items = administration["items"]
        if (len(items) != len(apps) or any(i["kind"] != "app" or i["integrationIds"] for i in items)
                or sorted(i["options"]["appId"] for i in items) != sorted(a["id"] for a in apps)):
            raise RecoveryRequired("Unexpected administrator items")
        for acl, group in zip(snapshot["acls"], (everyone, owners), strict=True):
            grants = [(p["group"]["id"], p["permission"]) for p in acl["groups"]]
            inherited = [(p["group"]["id"], p["permission"]) for p in acl["inherited"]]
            if (acl["users"] or grants != [(group["id"], "view")]
                    or inherited != [(owners["id"], "admin")]):
                raise RecoveryRequired("Unexpected board ACL; ordinary-user denial not established")

    def apply(self, *, approved=False, installed_routes=None, authenticate=None):
        try:
            return self._apply(approved=approved, installed_routes=installed_routes, authenticate=authenticate)
        except Exception:
            # Never interpolate transport exceptions, HTTP bodies, or callback data.
            raise RecoveryRequired("Homarr onboarding stopped; recovery required [REDACTED]") from None

    @staticmethod
    def _named(rows, name):
        matches = [row for row in rows if row["name"] == name]
        if len(matches) != 1:
            raise RecoveryRequired("Ambiguous identity inventory")
        return matches[0]

    def _owner(self):
        user = self._http("/api/auth/session")["user"]
        groups = self._rpc("group.selectable", {"withPermissions": True})
        owners = self._named(groups, "wildstone_owners")
        everyone = self._named(groups, "everyone")
        inventory = self._named(self._rpc("group.getAll"), "wildstone_owners")
        if (user["name"] != self.first_owner or "admin" not in user["permissions"]
                or "admin" not in owners["permissions"]
                or not any(member["name"] == self.first_owner for member in inventory["members"])):
            raise RecoveryRequired("First owner proof missing")
        return user, everyone, owners

    def _apply(self, *, approved=False, installed_routes=None, authenticate=None):
        if approved is not True:
            return "refused"
        if installed_routes != ROUTES:
            raise RecoveryRequired("Installed foundation route proof required")
        receipt = self._load()
        if receipt is not None:
            if receipt.get("state") != "complete":
                raise RecoveryRequired("Interrupted state; recovery required")
            # v2.15.0 getBoardByName repairs protected layouts during GET.
            # No public query exposes every layout for a safe precheck; neither
            # trust the old digest nor risk modifying user edits to verify it.
            raise RecoveryRequired("Pinned Homarr cannot safely verify completed onboarding")
        if self._rpc("onboard.currentStep")["current"] != "start" or not callable(authenticate):
            raise RecoveryRequired("Fresh OIDC onboarding required")
        self._save({"state": "pending"})
        claim = self._http("/api/onboarding/claim", method="POST")
        if claim.get("status") not in {"issued", "active"}:
            raise RecoveryRequired("Onboarding claim unavailable")
        self._rpc("onboard.nextStep", write=True)
        if self._rpc("onboard.currentStep")["current"] != "group":
            raise RecoveryRequired("External identity onboarding required")
        self._rpc("group.createInitialExternalGroup", {"name": "wildstone_owners"}, write=True)
        authenticate()
        user, everyone, owners = self._owner()
        existing_boards = self._rpc("board.catalog")
        existing_apps = self._rpc("app.selectable")
        # Pinned Homarr seeds a dashboard and support apps before onboarding.
        # Never adopt that board: create a new exact target and preserve the rest.
        if (any(b["name"].casefold() in {"household", "administration"} for b in existing_boards)
                or any(a["name"].casefold() in {name.casefold() for name, _ in LINKS}
                       or a["href"] in {href for _, href in LINKS} for a in existing_apps)):
            raise RecoveryRequired("Foundation board/link name conflict requires review")
        household_id = self._rpc("board.createBoard", {"name": "household", "columnCount": 10, "isPublic": False}, write=True)["boardId"]
        setup = self._rpc("onboard.completeSetup", {
            "server": {"defaultLocale": "en", "defaultColorScheme": "dark", "themeId": "default", "analyticsEnabled": False},
            "board": {"id": household_id, "name": "household", "layoutPreset": "balanced", "leftSidebar": False, "rightSidebar": False},
            "selectedIntegrationIds": [], "selectedAppIds": [], "integrations": [], "selectedDockerSourceIds": [],
            "selectedWidgetKinds": [], "apps": [],
        }, write=True)
        if setup["boardId"] != household_id:
            raise RecoveryRequired("Unexpected setup target; recovery required")
        self._rpc("board.saveGroupBoardPermissions", {"entityId": household_id, "permissions": [{"principalId": everyone["id"], "permission": "view"}]}, write=True)
        administration_id = self._rpc("board.createBoard", {"name": "administration", "columnCount": 10, "isPublic": False}, write=True)["boardId"]
        for name, href in LINKS:
            app_id = self._rpc("app.create", {"name": name, "href": href, "description": "Separate local administrator login" if name == "Arcane" else "Household sign-in", "iconUrl": ICON, "pingUrl": None}, write=True)["appId"]
            self._rpc("board.addItem", {"boardId": administration_id, "kind": "app", "options": {"appId": app_id}, "integrationIds": []}, write=True)
        self._rpc("board.saveGroupBoardPermissions", {"entityId": administration_id, "permissions": [{"principalId": owners["id"], "permission": "view"}]}, write=True)
        snapshot = self._snapshot()
        if (any(app not in snapshot["apps"] for app in existing_apps)
                or any(board not in self._rpc("board.catalog") for board in existing_boards)):
            raise RecoveryRequired("Existing inventory changed; recovery required")
        added = dict(snapshot, apps=[a for a in snapshot["apps"] if a["id"] not in {old["id"] for old in existing_apps}])
        self._verify(added, user, everyone, owners)
        self._save({"state": "complete", "digest": self._digest(snapshot)})
        return "complete"
