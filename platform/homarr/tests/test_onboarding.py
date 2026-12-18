"""Pinned v2.15.0 HTTP shapes; no Docker or real identity qualification."""
import importlib.util
import json
import secrets
from urllib.parse import urlsplit, parse_qs
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location("homarr_onboarding", Path(__file__).parents[1] / "onboarding.py")
MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MOD
SPEC.loader.exec_module(MOD)


ROUTES = frozenset({"https://wildstone.home.arpa", "https://auth.wildstone.home.arpa", "https://arcane.wildstone.home.arpa"})


class FakeHTTP:
    """Stateful HTTP fixture matching the pinned source, not a real server."""
    def __init__(self):
        self.step = "start"
        self.groups = [{"id": "everyone-id", "name": "everyone", "permissions": []}]
        self.boards = []
        self.apps = []
        self.acls = {}
        self.calls = []
        self.logged_in = False
        self.layout_repairs = 0

    def login(self):
        self.logged_in = True

    def __call__(self, path, *, method="GET", value=None):
        self.calls.append((method, path, value))
        if path == "/api/onboarding/claim":
            assert method == "POST"
            return {"status": 200, "body": json.dumps({"status": "issued"})}
        if path == "/api/auth/session":
            result = {"user": {"id": "owner-id", "name": "testowner", "permissions": ["admin"]}} if self.logged_in else {}
            return {"status": 200, "body": json.dumps(result)}
        parsed = urlsplit(path)
        procedure = parsed.path.removeprefix("/api/trpc/")
        arg = (parse_qs(parsed.query).get("input", [None])[0])
        data = json.loads(arg)["json"] if arg else (value or {}).get("json")
        queries = {"onboard.currentStep", "board.catalog", "app.selectable", "group.selectable", "group.getAll", "board.getBoardByName", "board.getBoardPermissions", "board.getAllBoards", "board.getItems"}
        assert method == ("GET" if procedure in queries else "POST"), procedure
        result = None
        if procedure == "onboard.currentStep": result = {"current": self.step, "previous": None}
        elif procedure == "onboard.nextStep": self.step = "group"
        elif procedure == "group.createInitialExternalGroup":
            assert data == {"name": "wildstone_owners"}
            self.step = "setup"
            self.groups.append({"id": "owner-group", "name": "wildstone_owners", "permissions": ["admin"]})
        elif procedure == "group.selectable": result = self.groups
        elif procedure == "group.getAll":
            result = [dict(g, members=[{"name": "testowner"}] if g["name"] == "wildstone_owners" and self.logged_in else []) for g in self.groups]
        elif procedure == "board.catalog": result = [{"id": b["id"], "name": b["name"]} for b in self.boards]
        elif procedure == "board.getAllBoards":
            result = [{"id": b["id"], "name": b["name"], "isPublic": b["isPublic"], "creator": {"id": b["creatorId"]}} for b in self.boards]
        elif procedure == "board.getItems":
            result = {"items": next(b["items"] for b in self.boards if b["id"] == data["boardId"]), "nextCursor": None}
        elif procedure == "app.selectable": result = self.apps
        elif procedure in {"onboard.completeSetup", "board.createBoard"}:
            name = data["board"]["name"] if procedure == "onboard.completeSetup" else data["name"]
            board = {"id": name + "-id", "name": name, "isPublic": False, "creatorId": "owner-id", "items": [], "customCss": ""}
            board["layouts"] = [{"id": name + "-mobile", "role": "mobile", "breakpoint": 0},
                                {"id": name + "-base", "role": "base", "breakpoint": 1024}]
            target_id = data["board"].get("id") if procedure == "onboard.completeSetup" else None
            if target_id:
                board = next(b for b in self.boards if b["id"] == target_id)
            elif procedure == "onboard.completeSetup" and len(self.boards) == 1:
                board = self.boards[0]
                board["name"] = name
            else:
                self.boards.append(board)
                self.acls[board["id"]] = {"inherited": [{"group": {"id": "owner-group", "name": "wildstone_owners"}, "permission": "admin"}], "users": [], "groups": []}
            result = {"boardId": board["id"]}
            if procedure == "onboard.completeSetup":
                assert data["apps"] == [] and data["selectedAppIds"] == []
                self.step = "finish"
        elif procedure == "board.getBoardByName":
            result = next(b for b in self.boards if b["name"] == data["name"])
            layouts = result["layouts"]
            mobile = [l for l in layouts if l["role"] == "mobile"]
            base = [l for l in layouts if l["role"] == "base"]
            # v2.15.0 board.ts:3094-3103,3155-3165 repairs during GET.
            if (len(mobile) != 1 or len(base) != 1 or mobile[0]["breakpoint"] != 0
                    or len({l["breakpoint"] for l in layouts}) != len(layouts)):
                self.layout_repairs += 1
                # Minimal observable stand-in for seeding, not the migration algorithm.
                result["layouts"] = [{"id": "repaired-mobile", "role": "mobile", "breakpoint": 0},
                                     {"id": "repaired-base", "role": "base", "breakpoint": 1024}]
        elif procedure == "board.getBoardPermissions": result = self.acls[data["id"]]
        elif procedure == "board.saveGroupBoardPermissions":
            self.acls[data["entityId"]]["groups"] = [{"group": {"id": p["principalId"], "name": next(g["name"] for g in self.groups if g["id"] == p["principalId"])}, "permission": p["permission"]} for p in data["permissions"]]
        elif procedure == "app.create":
            app = dict(data, id=data["name"] + "-id")
            self.apps.append(app)
            result = {"appId": app["id"]}
        elif procedure == "board.addItem":
            next(b for b in self.boards if b["id"] == data["boardId"])["items"].append({"id": str(len(self.apps)), "kind": "app", "options": data["options"], "integrationIds": []})
            result = {"itemId": str(len(self.apps))}
        else: raise AssertionError(procedure)
        return {"status": 200, "body": json.dumps({"result": {"data": {"json": result}}})}


class OnboardingTests(unittest.TestCase):
    def test_setup_wrong_returned_target_stops_before_acl(self):
        http = FakeHTTP()
        def wrong_target(path, **kwargs):
            response = http(path, **kwargs)
            if "onboard.completeSetup" in path:
                return {"status": 200, "body": json.dumps({"result": {"data": {"json": {"boardId": "old-board"}}}})}
            return response
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(MOD.RecoveryRequired):
                MOD.Onboarding(wrong_target, Path(directory) / "receipt.json", "testowner").apply(
                    approved=True, installed_routes=ROUTES, authenticate=http.login)
        self.assertFalse(any("saveGroupBoardPermissions" in path for _, path, _ in http.calls))

    def test_nonterminal_item_page_refuses_completion(self):
        http = FakeHTTP()
        def paginated(path, **kwargs):
            response = http(path, **kwargs)
            if "board.getItems" in path:
                doc = json.loads(response["body"])
                doc["result"]["data"]["json"]["nextCursor"] = "more-items"
                response["body"] = json.dumps(doc)
            return response
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            with self.assertRaises(MOD.RecoveryRequired):
                MOD.Onboarding(paginated, receipt, "testowner").apply(
                    approved=True, installed_routes=ROUTES, authenticate=http.login)
            self.assertEqual(json.loads(receipt.read_text())["state"], "pending")

    def test_fresh_seeded_dashboard_and_starter_apps_are_preserved(self):
        http = FakeHTTP()
        seed = {"id": "seed-board", "name": "dashboard", "isPublic": False, "creatorId": None,
                "items": [{"id": "seed-tile", "kind": "clock"}], "customCss": "preserve",
                "layouts": [{"id": "custom-layout", "role": "custom", "breakpoint": 7}]}
        http.boards.append(seed)
        http.acls["seed-board"] = {"inherited": [], "users": [], "groups": []}
        http.apps = [{"id": "seed-app-" + str(index), "name": name, "href": href} for index, (name, href) in enumerate([
            ("Help Translate", "https://homarr.dev/docs/community/translations"),
            ("Homarr Docs", "https://homarr.dev/docs/getting-started"),
            ("Homarr GitHub", "https://github.com/homarr-labs/homarr"),
            ("Support Homarr", "https://opencollective.com/homarr"),
        ])]
        before = json.dumps([seed, http.apps, http.acls["seed-board"]], sort_keys=True)
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(MOD.Onboarding(http, Path(directory) / "receipt.json", "testowner").apply(
                approved=True, installed_routes=ROUTES, authenticate=http.login), "complete")
        self.assertEqual(json.dumps([http.boards[0], http.apps[:4], http.acls["seed-board"]], sort_keys=True), before)
        self.assertEqual(len(http.boards), 3)
        self.assertEqual(len(http.apps), 6)
        self.assertEqual(http.layout_repairs, 0)
        setup = next(v["json"] for _, p, v in http.calls if p == "/api/trpc/onboard.completeSetup")
        self.assertEqual(setup["board"]["id"], "household-id")

    def test_fresh_readback_never_calls_repairing_board_query(self):
        http = FakeHTTP()
        def nonrepairing(path, **kwargs):
            if "board.getBoardByName" in path:
                raise AssertionError("Repairing GET forbidden")
            return http(path, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(MOD.Onboarding(nonrepairing, Path(directory) / "receipt.json", "testowner").apply(
                approved=True, installed_routes=ROUTES, authenticate=http.login), "complete")
        self.assertEqual(http.layout_repairs, 0)

    def test_setup_targets_explicit_new_board_even_when_catalog_empty(self):
        http = FakeHTTP()
        with tempfile.TemporaryDirectory() as directory:
            MOD.Onboarding(http, Path(directory) / "receipt.json", "testowner").apply(
                approved=True, installed_routes=ROUTES, authenticate=http.login)
        setup = next(v["json"] for _, p, v in http.calls if p == "/api/trpc/onboard.completeSetup")
        self.assertEqual(setup["board"].get("id"), "household-id")
        posts = [p for method, p, _ in http.calls if method == "POST"]
        self.assertLess(posts.index("/api/trpc/board.createBoard"), posts.index("/api/trpc/onboard.completeSetup"))

    def test_fresh_claim_login_and_exact_foundation_boards(self):
        http = FakeHTTP()
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            adapter = MOD.Onboarding(http, receipt, "testowner")
            self.assertEqual(adapter.apply(approved=True, installed_routes=ROUTES, authenticate=http.login), "complete")
            self.assertEqual([b["name"] for b in http.boards], ["household", "administration"])
            self.assertEqual(http.boards[0]["items"], [])
            self.assertEqual({a["href"] for a in http.apps}, {"https://arcane.wildstone.home.arpa", "https://auth.wildstone.home.arpa"})
            self.assertEqual(http.acls["administration-id"]["groups"], [{"group": {"id": "owner-group", "name": "wildstone_owners"}, "permission": "view"}])
            self.assertEqual(http.acls["household-id"]["groups"][0]["group"]["id"], "everyone-id")
            self.assertEqual(json.loads(receipt.read_text())["state"], "complete")
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            for board in http.boards:
                self.assertTrue(any("board.getBoardPermissions" in path and board["id"] in path for _, path, _ in http.calls))

    def test_completed_rerun_refuses_before_repair_capable_observation(self):
        faults = ("unchanged", "missing-mobile", "missing-base", "mobile-breakpoint", "duplicate-breakpoint", "duplicate-mobile", "duplicate-base")
        for fault in faults:
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                http = FakeHTTP()
                receipt = Path(directory) / "receipt.json"
                adapter = MOD.Onboarding(http, receipt, "testowner")
                self.assertEqual(adapter.apply(approved=True, installed_routes=ROUTES, authenticate=http.login), "complete")
                layouts = http.boards[0]["layouts"]
                if fault == "missing-mobile": layouts.pop(0)
                if fault == "missing-base": layouts.pop()
                if fault == "mobile-breakpoint": layouts[0]["breakpoint"] = 100
                if fault == "duplicate-breakpoint": layouts.append({"id": "custom", "role": "custom", "breakpoint": 1024})
                if fault == "duplicate-mobile": layouts.append({"id": "extra-mobile", "role": "mobile", "breakpoint": 100})
                if fault == "duplicate-base": layouts.append({"id": "extra-base", "role": "base", "breakpoint": 100})
                before = json.dumps([http.boards, http.apps, http.acls])
                evidence = receipt.read_bytes()
                http.calls.clear()
                login = mock.Mock(side_effect=AssertionError("Rerun must not authenticate"))
                with mock.patch.object(adapter, "_save", side_effect=AssertionError("Rerun must not write evidence")) as save:
                    with self.assertRaises(MOD.RecoveryRequired):
                        adapter.apply(approved=True, installed_routes=ROUTES, authenticate=login)
                save.assert_not_called()
                login.assert_not_called()
                self.assertEqual(json.dumps([http.boards, http.apps, http.acls]), before)
                self.assertEqual(http.layout_repairs, 0)
                self.assertEqual(http.calls, [])
                self.assertEqual(receipt.read_bytes(), evidence)

    def test_interrupted_write_is_redacted_and_never_replayed(self):
        http = FakeHTTP()
        def interrupted(path, **kwargs):
            result = http(path, **kwargs)
            if path == "/api/trpc/board.addItem":
                raise OSError("REPLACED-PRIVATE-SESSION")
            return result
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            adapter = MOD.Onboarding(interrupted, receipt, "testowner")
            with self.assertRaises(MOD.RecoveryRequired) as caught:
                adapter.apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
            self.assertNotIn("REPLACED-PRIVATE-SESSION", str(caught.exception))
            self.assertEqual(json.loads(receipt.read_text())["state"], "pending")
            http.calls.clear()
            with self.assertRaises(MOD.RecoveryRequired):
                adapter.apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
            self.assertEqual(http.calls, [])

    def test_owner_proof_precedes_setup_and_grants(self):
        for fault in ("session-name", "session-admin", "membership", "group-admin"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                http = FakeHTTP()
                def tampered(path, **kwargs):
                    response = http(path, **kwargs)
                    document = json.loads(response["body"])
                    if path == "/api/auth/session":
                        if fault == "session-name": document["user"]["name"] = "otherowner"
                        if fault == "session-admin": document["user"]["permissions"] = []
                    if "group.getAll" in path and fault == "membership":
                        document["result"]["data"]["json"][1]["members"] = []
                    if "group.selectable" in path and fault == "group-admin":
                        document["result"]["data"]["json"][1]["permissions"] = []
                    return dict(response, body=json.dumps(document))
                adapter = MOD.Onboarding(tampered, Path(directory) / "receipt.json", "testowner")
                with self.assertRaises(MOD.RecoveryRequired):
                    adapter.apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
                self.assertEqual(http.boards, [])
                self.assertEqual(http.apps, [])

    def test_missing_or_unapproved_foundation_routes_refuse_before_effects(self):
        for routes in (None, ROUTES - {"https://arcane.wildstone.home.arpa"}, ROUTES | {"https://lldap.wildstone.home.arpa"}):
            with self.subTest(routes=routes), tempfile.TemporaryDirectory() as directory:
                http = FakeHTTP()
                receipt = Path(directory) / "receipt.json"
                with self.assertRaises(MOD.RecoveryRequired):
                    MOD.Onboarding(http, receipt, "testowner").apply(approved=True, installed_routes=routes, authenticate=http.login)
                self.assertEqual(http.calls, [])
                self.assertFalse(receipt.exists())

    def test_nonfresh_or_existing_inventory_is_never_seeded(self):
        for fault in ("step", "boards", "apps"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                http = FakeHTTP()
                if fault == "step": http.step = "finish"
                if fault == "boards": http.boards.append({"id": "existing-id", "name": "household", "items": []})
                if fault == "apps": http.apps.append({"id": "existing-app", "name": "Arcane", "href": "https://arcane.wildstone.home.arpa"})
                before = json.dumps([http.boards, http.apps])
                with self.assertRaises(MOD.RecoveryRequired):
                    MOD.Onboarding(http, Path(directory) / "receipt.json", "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
                self.assertEqual(json.dumps([http.boards, http.apps]), before)
                self.assertFalse(any("completeSetup" in p or "saveGroupBoardPermissions" in p for _, p, _ in http.calls))

    def test_exact_readback_rejects_ordinary_user_admin_access_or_wrong_tiles(self):
        faults = ("public", "creator", "user-grant", "everyone-admin", "inherited", "missing-link", "wrong-url", "extra-tile", "shared-arcane")
        for fault in faults:
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                http = FakeHTTP()
                def corrupted(path, **kwargs):
                    response = http(path, **kwargs)
                    if "board.getAllBoards" in path and fault in {"public", "creator"}:
                        doc = json.loads(response["body"])
                        board = next(b for b in doc["result"]["data"]["json"] if b["name"] == "administration")
                        if fault == "public": board["isPublic"] = True
                        if fault == "creator": board["creator"] = {"id": "ordinary-user"}
                        response["body"] = json.dumps(doc)
                    if "board.getItems" in path and "administration-id" in path:
                        doc = json.loads(response["body"])
                        items = doc["result"]["data"]["json"]["items"]
                        if fault == "missing-link": items.pop()
                        if fault == "extra-tile": items.append(dict(items[0]))
                        response["body"] = json.dumps(doc)
                    if "board.getItems" in path and "household-id" in path and fault == "shared-arcane":
                        doc = json.loads(response["body"])
                        doc["result"]["data"]["json"]["items"] = http.boards[1]["items"]
                        response["body"] = json.dumps(doc)
                    if "board.getBoardPermissions" in path and "administration-id" in path:
                        doc = json.loads(response["body"])
                        acl = doc["result"]["data"]["json"]
                        if fault == "user-grant": acl["users"] = [{"user": {"id": "ordinary-user"}, "permission": "view"}]
                        if fault == "everyone-admin": acl["groups"] += [{"group": {"id": "everyone-id", "name": "everyone"}, "permission": "view"}]
                        if fault == "inherited": acl["inherited"] += [{"group": {"id": "everyone-id", "name": "everyone"}, "permission": "board-view-all"}]
                        response["body"] = json.dumps(doc)
                    if "app.selectable" in path and http.apps and fault == "wrong-url":
                        doc = json.loads(response["body"])
                        doc["result"]["data"]["json"][0]["href"] = "https://uninstalled.invalid"
                        response["body"] = json.dumps(doc)
                    return response
                receipt = Path(directory) / "receipt.json"
                with self.assertRaises(MOD.RecoveryRequired):
                    MOD.Onboarding(corrupted, receipt, "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
                self.assertEqual(json.loads(receipt.read_text())["state"], "pending")

    def test_rerun_preserves_owner_failure_and_all_user_edits_without_http(self):
        for fault in ("owner", "css", "url", "acl"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                http = FakeHTTP()
                adapter = MOD.Onboarding(http, Path(directory) / "receipt.json", "testowner")
                adapter.apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
                if fault == "owner": http.logged_in = False
                if fault == "css": http.boards[0]["customCss"] = "body { color: red; }"
                if fault == "url": http.apps[0]["href"] = "https://user-edit.invalid"
                if fault == "acl": http.acls["administration-id"]["groups"] = []
                before = json.dumps([http.boards, http.apps, http.acls])
                http.calls.clear()
                with self.assertRaises(MOD.RecoveryRequired):
                    adapter.apply(approved=True, installed_routes=ROUTES)
                self.assertEqual(json.dumps([http.boards, http.apps, http.acls]), before)
                self.assertEqual(http.calls, [])

    def test_receipt_boundary_refuses_unsafe_paths_before_http(self):
        for fault in ("symlink", "dangling", "public", "corrupt"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                http = FakeHTTP()
                root = Path(directory)
                receipt = root / "receipt.json"
                target = root / "target"
                if fault in ("symlink", "dangling"):
                    if fault == "symlink": target.write_text("preserve")
                    receipt.symlink_to(target)
                else:
                    receipt.write_text("invalid")
                    receipt.chmod(0o644 if fault == "public" else 0o600)
                with self.assertRaises(MOD.RecoveryRequired):
                    MOD.Onboarding(http, receipt, "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
                self.assertEqual(http.calls, [])
                if fault == "symlink": self.assertEqual(target.read_text(), "preserve")

    def test_racing_receipt_is_not_overwritten_or_replayed(self):
        http = FakeHTTP()
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            def racing(path, **kwargs):
                result = http(path, **kwargs)
                if "onboard.currentStep" in path:
                    receipt.write_text('{"state":"pending","other_writer":true}')
                    receipt.chmod(0o600)
                return result
            with self.assertRaises(MOD.RecoveryRequired):
                MOD.Onboarding(racing, receipt, "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
            self.assertTrue(json.loads(receipt.read_text())["other_writer"])
            self.assertTrue(all(method == "GET" for method, _, _ in http.calls))

    def test_receipt_contains_no_raw_api_documents(self):
        http = FakeHTTP()
        private_value = secrets.token_urlsafe(32)
        def private_document(path, **kwargs):
            response = http(path, **kwargs)
            if "board.getItems" in path:
                doc = json.loads(response["body"])
                for item in doc["result"]["data"]["json"]["items"]:
                    item["advancedOptions"] = {"privateFixture": private_value}
                response["body"] = json.dumps(doc)
            return response
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            self.assertEqual(MOD.Onboarding(private_document, receipt, "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=http.login), "complete")
            self.assertNotIn(private_value, receipt.read_text())
            self.assertNotIn("snapshot", json.loads(receipt.read_text()))

    def test_pending_directory_is_synced_before_claim_and_completion_is_atomic(self):
        http = FakeHTTP()
        syncs = []
        real_fsync = MOD.os.fsync
        def synced(fd):
            import stat
            syncs.append(stat.S_ISDIR(MOD.os.fstat(fd).st_mode))
            return real_fsync(fd)
        def observed(path, **kwargs):
            if path == "/api/onboarding/claim":
                self.assertIn(True, syncs)
            return http(path, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            adapter = MOD.Onboarding(observed, receipt, "testowner")
            with mock.patch.object(MOD.os, "fsync", side_effect=synced), mock.patch.object(MOD.os, "replace", side_effect=OSError("REPLACED-PRIVATE-ERROR")):
                with self.assertRaises(MOD.RecoveryRequired):
                    adapter.apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
            self.assertEqual(json.loads(receipt.read_text())["state"], "pending")
            self.assertEqual(len(http.boards), 2)
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["receipt.json"])

    def test_receipt_requires_private_owned_directory_and_valid_document(self):
        for fault in ("directory", "null", "list", "bad-state", "bad-digest"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                receipt = root / "receipt.json"
                if fault == "directory": root.chmod(0o755)
                else:
                    receipt.write_text({"null": "null", "list": "[]", "bad-state": '{"state":"unknown"}', "bad-digest": '{"state":"complete","digest":"invalid"}'}[fault])
                    receipt.chmod(0o600)
                http = FakeHTTP()
                with self.assertRaises(MOD.RecoveryRequired):
                    MOD.Onboarding(http, receipt, "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
                self.assertEqual(http.calls, [])

    def test_claim_must_be_issued_and_external_group_step_must_be_observed(self):
        for fault in ("claim", "credentials-step"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as directory:
                http = FakeHTTP()
                def unexpected(path, **kwargs):
                    response = http(path, **kwargs)
                    if path == "/api/onboarding/claim" and fault == "claim":
                        return {"status": 200, "body": '{"status":"unavailable"}'}
                    if path == "/api/trpc/onboard.nextStep" and fault == "credentials-step":
                        http.step = "user"
                    return response
                with self.assertRaises(MOD.RecoveryRequired):
                    MOD.Onboarding(unexpected, Path(directory) / "receipt.json", "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
                self.assertFalse(any("createInitialExternalGroup" in path for _, path, _ in http.calls))

    def test_every_write_boundary_stops_on_unknown_response_without_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline = FakeHTTP()
            MOD.Onboarding(baseline, Path(directory) / "receipt.json", "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=baseline.login)
            expected_posts = [path for method, path, _ in baseline.calls if method == "POST"]
        self.assertEqual(len(expected_posts), 12)
        exercised = set()
        for index, path in enumerate(expected_posts):
            for failure in ("before-send", "lost-response", "http-denied", "malformed"):
                with self.subTest(index=index, path=path, failure=failure), tempfile.TemporaryDirectory() as directory:
                    http = FakeHTTP()
                    count = 0
                    def interrupted(target, **kwargs):
                        nonlocal count
                        selected = kwargs.get("method") == "POST" and count == index
                        if kwargs.get("method") == "POST": count += 1
                        if selected and failure == "before-send": raise OSError("REPLACED-TRANSPORT")
                        result = http(target, **kwargs)
                        if selected:
                            if failure == "lost-response": raise OSError("REPLACED-TRANSPORT")
                            if failure == "http-denied": return {"status": 403, "body": "REPLACED-PRIVATE-ERROR"}
                            if failure == "malformed": return {"status": 200, "body": "not-json"}
                        return result
                    receipt = Path(directory) / "receipt.json"
                    adapter = MOD.Onboarding(interrupted, receipt, "testowner")
                    with self.assertRaises(MOD.RecoveryRequired):
                        adapter.apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
                    self.assertEqual(json.loads(receipt.read_text())["state"], "pending")
                    self.assertEqual(count, index + 1)
                    http.calls.clear()
                    with self.assertRaises(MOD.RecoveryRequired):
                        adapter.apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
                    self.assertEqual(http.calls, [])
                    exercised.add((index, failure))
        self.assertEqual(exercised, {(i, f) for i in range(len(expected_posts)) for f in ("before-send", "lost-response", "http-denied", "malformed")})

    def test_oversized_http_body_is_refused_before_parsing(self):
        calls = []
        def oversized(path, **kwargs):
            calls.append(path)
            return {"status": 200, "body": " " * (2 * 1024 * 1024) + '{"result":{"data":{"json":{"current":"start"}}}}'}
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            with self.assertRaises(MOD.RecoveryRequired):
                MOD.Onboarding(oversized, receipt, "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=lambda: None)
            self.assertEqual(calls, ["/api/trpc/onboard.currentStep"])
            self.assertFalse(receipt.exists())

    def test_private_receipt_mode_is_exact_under_restrictive_umask(self):
        http = FakeHTTP()
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            prior = MOD.os.umask(0o777)
            try:
                MOD.Onboarding(http, receipt, "testowner").apply(approved=True, installed_routes=ROUTES, authenticate=http.login)
            finally:
                MOD.os.umask(prior)
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def test_refusal_does_not_claim_or_write_receipt(self):
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            adapter = MOD.Onboarding(lambda *a, **kw: calls.append(a), receipt, "testowner")
            self.assertEqual(adapter.apply(approved=False), "refused")
            self.assertEqual(calls, [])
            self.assertFalse(receipt.exists())


if __name__ == "__main__":
    unittest.main()
