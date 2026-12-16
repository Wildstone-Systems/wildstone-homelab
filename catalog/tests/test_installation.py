import hashlib
import json
import unittest
from copy import deepcopy
from pathlib import Path
from unittest import mock

from catalog import installation
from catalog.schema import MAX_COLLECTION_ITEMS, MAX_PATH_CHARS, MAX_RAW_JSON_BYTES, MAX_TEXT_CHARS, ValidationError
from catalog.tests.schema_validation import ValidationError as SchemaValidationError
from catalog.tests.schema_validation import validate


ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / "catalog/schemas/install-request-v1.schema.json"


def valid_document():
    return {
        "schema_version": 1,
        "request_id": "123e4567-e89b-42d3-a456-426614174000",
        "catalog": {
            "id": "wildstone-bundled",
            "version": "3",
            "digest": "a" * 64,
        },
        "project_name": "audiobookshelf",
        "service_id": "svc_0123456789abcdef0123456789abcdef",
        "designated_host": "host_0123456789abcdef0123456789abcdef",
        "bindings": [
            {"id": "podcasts", "path": "/srv/media/podcasts"},
            {"id": "config", "path": "/srv/wildstone/apps/audiobookshelf/config"},
        ],
        "options": {
            "application_origin": "https://books.wildstone.home.arpa",
            "timezone": "America/Chicago",
            "homarr_origin": "https://wildstone.home.arpa",
            "homarr_board": "Home",
        },
    }


class InstallRequestV1Tests(unittest.TestCase):
    def test_parses_closed_request_and_produces_known_canonical_digest(self):
        document = valid_document()
        request = installation.InstallRequestV1.from_json(
            json.dumps(document, indent=2).encode("utf-8")
        )

        expected = (
            b'{"bindings":[{"id":"config","path":"/srv/wildstone/apps/audiobookshelf/config"},'
            b'{"id":"podcasts","path":"/srv/media/podcasts"}],'
            b'"catalog":{"digest":"' + b"a" * 64 + b'","id":"wildstone-bundled","version":"3"},'
            b'"designated_host":"host_0123456789abcdef0123456789abcdef",'
            b'"options":{"application_origin":"https://books.wildstone.home.arpa",'
            b'"homarr_board":"Home","homarr_origin":"https://wildstone.home.arpa",'
            b'"timezone":"America/Chicago"},"project_name":"audiobookshelf",'
            b'"request_id":"123e4567-e89b-42d3-a456-426614174000",'
            b'"schema_version":1,"service_id":"svc_0123456789abcdef0123456789abcdef"}'
        )
        self.assertEqual(request.canonical_json, expected)
        self.assertEqual(
            request.request_sha256,
            "9055a4087f01b945e8895686ea54dfa0b21cf1ce9ceeb7339f8d7e53c5891033",
        )
        self.assertEqual(request.request_sha256, hashlib.sha256(expected).hexdigest())

        alternate = {key: document[key] for key in reversed(document)}
        alternate["bindings"] = list(reversed(document["bindings"]))
        equivalent = installation.InstallRequestV1.from_json(
            json.dumps(alternate, sort_keys=True, separators=(",", ":")).encode()
        )
        self.assertEqual(equivalent.canonical_json, request.canonical_json)
        self.assertEqual(equivalent.request_sha256, request.request_sha256)

    def test_rejects_duplicate_unknown_and_non_exact_json_shapes(self):
        document = valid_document()
        invalid_documents = []
        for path, value in (
            (("schema_version",), True),
            (("request_id",), 7),
            (("catalog",), []),
            (("bindings",), "config"),
            (("options", "homarr_board"), ["Home"]),
        ):
            changed = deepcopy(document)
            target = changed
            for component in path[:-1]:
                target = target[component]
            target[path[-1]] = value
            invalid_documents.append(changed)

        unknown_top = deepcopy(document)
        unknown_top["password"] = "not-allowed"
        invalid_documents.append(unknown_top)
        unknown_nested = deepcopy(document)
        unknown_nested["bindings"][0]["mount_source"] = "/secret/path"
        invalid_documents.append(unknown_nested)
        secret_option = deepcopy(document)
        secret_option["options"]["api_key_file"] = "/run/secrets/homarr"
        invalid_documents.append(secret_option)

        for changed in invalid_documents:
            with self.subTest(changed=changed), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(changed).encode())

        duplicate = json.dumps(document).replace(
            '"schema_version": 1', '"schema_version": 1, "schema_version": 1', 1
        )
        with self.assertRaises(ValidationError):
            installation.InstallRequestV1.from_json(duplicate.encode())
        with self.assertRaises(ValidationError):
            installation.InstallRequestV1.from_json(b" " * (MAX_RAW_JSON_BYTES + 1))

    def test_rejects_noncanonical_duplicate_and_overlapping_bindings(self):
        invalid_paths = (
            "relative/path",
            "/",
            "/srv//media",
            "/srv/./media",
            "/srv/../media",
            "/srv/media/",
            "/srv\\media",
            "/srv/cafe\u0301",
            "/srv/media\u0000archive",
            "/srv/media\u0085archive",
            "/" + "x" * MAX_PATH_CHARS,
        )
        for path in invalid_paths:
            changed = deepcopy(valid_document())
            changed["bindings"][0]["path"] = path
            with self.subTest(path=path), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(changed).encode())

        binding_sets = (
            [
                {"id": "config", "path": "/srv/one"},
                {"id": "config", "path": "/srv/two"},
            ],
            [
                {"id": "one", "path": "/srv/data"},
                {"id": "two", "path": "/srv/data"},
            ],
            [
                {"id": "one", "path": "/srv/data"},
                {"id": "two", "path": "/srv/data/child"},
            ],
            [
                {"id": "one", "path": "/srv/Data"},
                {"id": "two", "path": "/srv/data/child"},
            ],
        )
        for bindings in binding_sets:
            changed = deepcopy(valid_document())
            changed["bindings"] = bindings
            with self.subTest(bindings=bindings), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(changed).encode())

    def test_rejects_noncanonical_origins_timezone_and_reviewed_text(self):
        invalid_options = (
            ("application_origin", "http://books.example.test"),
            ("application_origin", "https://Books.example.test"),
            ("application_origin", "https://books.example.test/"),
            ("application_origin", "https://books.example.test:443"),
            ("application_origin", "https://user:pass@books.example.test"),
            ("application_origin", "https://books.example.test?x=1"),
            ("application_origin", "https://books.example.test#x"),
            ("application_origin", "https://books.example.test."),
            ("homarr_origin", "http://homarr.example.test"),
            ("homarr_origin", "http://127.0.0.1:07575"),
            ("timezone", "Not/AZone"),
            ("timezone", "US/Central"),
            ("timezone", "America/Chicago "),
            ("homarr_board", "cafe\u0301"),
            ("homarr_board", "Home\u0000Private"),
            ("homarr_board", "x" * (MAX_TEXT_CHARS + 1)),
        )
        for field, value in invalid_options:
            changed = deepcopy(valid_document())
            changed["options"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(changed).encode())

        loopback = deepcopy(valid_document())
        loopback["options"]["homarr_origin"] = "http://127.0.0.1:7575"
        parsed = installation.InstallRequestV1.from_json(json.dumps(loopback).encode())
        self.assertEqual(parsed.options.homarr_origin, "http://127.0.0.1:7575")

    def test_ipv6_origins_require_compressed_lowercase_spelling(self):
        noncanonical = deepcopy(valid_document())
        noncanonical["options"]["application_origin"] = (
            "https://[2001:0db8:0000:0000:0000:0000:0000:0001]"
        )
        with self.assertRaises(ValidationError):
            installation.InstallRequestV1.from_json(json.dumps(noncanonical).encode())

        canonical = deepcopy(valid_document())
        canonical["options"]["application_origin"] = "https://[2001:db8::1]"
        parsed = installation.InstallRequestV1.from_json(json.dumps(canonical).encode())
        self.assertEqual(parsed.options.application_origin, "https://[2001:db8::1]")

    def test_rejects_ipv4_mapped_ipv6_origins_by_address_semantics(self):
        for field in ("application_origin", "homarr_origin"):
            for origin in (
                "https://[::ffff:192.0.2.1]",
                "https://[::ffff:c000:201]",
            ):
                changed = deepcopy(valid_document())
                changed["options"][field] = origin
                with self.subTest(field=field, origin=origin), self.assertRaises(
                    ValidationError
                ):
                    installation.InstallRequestV1.from_json(json.dumps(changed).encode())

    def test_origin_ports_are_bounded_and_canonical(self):
        for field in ("application_origin", "homarr_origin"):
            zero = deepcopy(valid_document())
            zero["options"][field] = "https://books.example.test:0"
            with self.subTest(field=field, port=0), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(zero).encode())

            for port in (1, 65535):
                bounded = deepcopy(valid_document())
                bounded["options"][field] = f"https://books.example.test:{port}"
                parsed = installation.InstallRequestV1.from_json(
                    json.dumps(bounded).encode()
                )
                self.assertEqual(
                    getattr(parsed.options, field),
                    f"https://books.example.test:{port}",
                )

        for port in (0, 80):
            changed = deepcopy(valid_document())
            changed["options"]["homarr_origin"] = f"http://127.0.0.1:{port}"
            with self.subTest(scheme="http", port=port), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(changed).encode())
        for port in (1, 65535):
            changed = deepcopy(valid_document())
            changed["options"]["homarr_origin"] = f"http://127.0.0.1:{port}"
            parsed = installation.InstallRequestV1.from_json(json.dumps(changed).encode())
            self.assertEqual(parsed.options.homarr_origin, f"http://127.0.0.1:{port}")

    def test_timezone_accepts_only_canonical_tab_authority_names(self):
        for alias in (
            "America/Atka",
            "America/Coral_Harbour",
            "Asia/Chongqing",
            "Europe/Belfast",
        ):
            changed = deepcopy(valid_document())
            changed["options"]["timezone"] = alias
            with self.subTest(alias=alias), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(changed).encode())

        for canonical in ("UTC", "America/Adak", "Asia/Shanghai", "Europe/London"):
            changed = deepcopy(valid_document())
            changed["options"]["timezone"] = canonical
            parsed = installation.InstallRequestV1.from_json(json.dumps(changed).encode())
            self.assertEqual(parsed.options.timezone, canonical)

    def test_timezone_fails_closed_without_bounded_canonical_authority(self):
        with mock.patch.object(installation, "TZPATH", (), create=True):
            with self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(
                    json.dumps(valid_document()).encode()
                )

    def test_rejects_invalid_identifiers_versions_and_collection_bounds(self):
        invalid_fields = (
            (("schema_version",), 2),
            (("request_id",), "123E4567-E89B-42D3-A456-426614174000"),
            (("request_id",), "not-a-uuid"),
            (("catalog", "id"), "Wildstone"),
            (("catalog", "version"), "03"),
            (("catalog", "digest"), "A" * 64),
            (("project_name",), "Audiobookshelf"),
            (("service_id",), "svc_short"),
            (("designated_host",), "host_short"),
            (("bindings", 0, "id"), "Config"),
        )
        for path, value in invalid_fields:
            changed = deepcopy(valid_document())
            target = changed
            for component in path[:-1]:
                target = target[component]
            target[path[-1]] = value
            with self.subTest(path=path, value=value), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(changed).encode())

        for bindings in ([], [
            {"id": f"item-{index}", "path": f"/srv/item-{index}"}
            for index in range(MAX_COLLECTION_ITEMS + 1)
        ]):
            changed = deepcopy(valid_document())
            changed["bindings"] = bindings
            with self.subTest(count=len(bindings)), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(changed).encode())


class InstallRequestSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    def test_schema_is_closed_and_differentially_aligned(self):
        document = valid_document()
        validate(document, self.schema)
        self.assertEqual(
            set(self.schema["required"]),
            {
                "schema_version", "request_id", "catalog", "project_name",
                "service_id", "designated_host", "bindings", "options",
            },
        )
        object_nodes = [
            self.schema,
            self.schema["properties"]["catalog"],
            self.schema["properties"]["bindings"]["items"],
            self.schema["properties"]["options"],
        ]
        self.assertTrue(all(node.get("additionalProperties") is False for node in object_nodes))
        self.assertEqual(self.schema["properties"]["schema_version"], {"const": 1})
        self.assertEqual(self.schema["properties"]["request_id"]["format"], "uuid")
        options = self.schema["properties"]["options"]["properties"]
        self.assertEqual(options["application_origin"]["format"], "uri")
        self.assertEqual(options["homarr_origin"]["format"], "uri")
        self.assertEqual(options["timezone"]["format"], "iana-time-zone")
        self.assertEqual(
            options["application_origin"]["x-runtime-invariants"],
            ["canonical-ip-literal", "reject-ipv4-mapped-ipv6"],
        )
        self.assertEqual(
            options["homarr_origin"]["x-runtime-invariants"],
            ["canonical-ip-literal", "reject-ipv4-mapped-ipv6"],
        )
        self.assertEqual(self.schema["properties"]["bindings"]["maxItems"], MAX_COLLECTION_ITEMS)

        for field in ("application_origin", "homarr_origin"):
            for port in (1, 65535):
                bounded = deepcopy(document)
                bounded["options"][field] = f"https://books.example.test:{port}"
                validate(bounded, self.schema)
            for port in (0, 443, 65536):
                unbounded = deepcopy(document)
                unbounded["options"][field] = f"https://books.example.test:{port}"
                with self.subTest(field=field, port=port), self.assertRaises(
                    SchemaValidationError
                ):
                    validate(unbounded, self.schema)

        for port in (1, 65535):
            bounded = deepcopy(document)
            bounded["options"]["homarr_origin"] = f"http://127.0.0.1:{port}"
            validate(bounded, self.schema)
        for port in (0, 80, 65536):
            unbounded = deepcopy(document)
            unbounded["options"]["homarr_origin"] = f"http://127.0.0.1:{port}"
            with self.subTest(scheme="http", port=port), self.assertRaises(
                SchemaValidationError
            ):
                validate(unbounded, self.schema)

        for field in ("application_origin", "homarr_origin"):
            for origin in (
                "https://[::ffff:192.0.2.1]",
                "https://[::ffff:c000:201]",
            ):
                mapped = deepcopy(document)
                mapped["options"][field] = origin
                with self.subTest(field=field, mapped_origin=origin), self.assertRaises(
                    SchemaValidationError
                ):
                    validate(mapped, self.schema)

        shared_rejections = []
        for path, value in (
            (("schema_version",), 2),
            (("catalog", "version"), "03"),
            (("service_id",), "svc_short"),
            (("bindings",), []),
            (("bindings", 0, "path"), "/srv//media"),
            (("options", "application_origin"), "http://books.example.test"),
            (("options", "homarr_board"), "x" * (MAX_TEXT_CHARS + 1)),
        ):
            changed = deepcopy(document)
            target = changed
            for component in path[:-1]:
                target = target[component]
            target[path[-1]] = value
            shared_rejections.append(changed)
        unknown = deepcopy(document)
        unknown["options"]["password"] = "forbidden"
        shared_rejections.append(unknown)

        for changed in shared_rejections:
            with self.subTest(changed=changed):
                with self.assertRaises(SchemaValidationError):
                    validate(changed, self.schema)
                with self.assertRaises(ValidationError):
                    installation.InstallRequestV1.from_json(json.dumps(changed).encode())

        runtime_only_cases = []
        overlapping = deepcopy(document)
        overlapping["bindings"][1]["path"] = "/srv/media/podcasts/child"
        runtime_only_cases.append(overlapping)
        expanded_ipv6 = deepcopy(document)
        expanded_ipv6["options"]["application_origin"] = (
            "https://[2001:0db8:0000:0000:0000:0000:0000:0001]"
        )
        runtime_only_cases.append(expanded_ipv6)
        unknown_timezone = deepcopy(document)
        unknown_timezone["options"]["timezone"] = "Not/AZone"
        runtime_only_cases.append(unknown_timezone)
        for alias in (
            "America/Atka",
            "America/Coral_Harbour",
            "Asia/Chongqing",
            "Europe/Belfast",
        ):
            alias_document = deepcopy(document)
            alias_document["options"]["timezone"] = alias
            runtime_only_cases.append(alias_document)
        unicode_control = deepcopy(document)
        unicode_control["bindings"][0]["path"] = "/srv/media\u0085archive"
        runtime_only_cases.append(unicode_control)
        for runtime_only in runtime_only_cases:
            validate(runtime_only, self.schema)
            with self.subTest(runtime_only=runtime_only), self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(runtime_only).encode())

    def test_schema_sabotage_proves_closed_const_format_and_bounds_constraints(self):
        cases = []

        weakened = deepcopy(self.schema)
        weakened["properties"]["options"]["additionalProperties"] = True
        unsafe = deepcopy(valid_document())
        unsafe["options"]["credential_path"] = "/run/secrets/key"
        cases.append((weakened, unsafe))

        weakened = deepcopy(self.schema)
        weakened["properties"]["schema_version"] = {"type": "integer"}
        unsafe = deepcopy(valid_document())
        unsafe["schema_version"] = 2
        cases.append((weakened, unsafe))

        weakened = deepcopy(self.schema)
        weakened["properties"]["catalog"]["properties"]["version"].pop("pattern")
        unsafe = deepcopy(valid_document())
        unsafe["catalog"]["version"] = "03"
        cases.append((weakened, unsafe))

        weakened = deepcopy(self.schema)
        weakened["properties"]["options"]["properties"]["application_origin"].pop("pattern")
        unsafe = deepcopy(valid_document())
        unsafe["options"]["application_origin"] = "http://books.example.test"
        cases.append((weakened, unsafe))

        weakened = deepcopy(self.schema)
        weakened["properties"]["bindings"].pop("maxItems")
        unsafe = deepcopy(valid_document())
        unsafe["bindings"] = [
            {"id": f"item-{index}", "path": f"/srv/item-{index}"}
            for index in range(MAX_COLLECTION_ITEMS + 1)
        ]
        cases.append((weakened, unsafe))

        for weakened, unsafe in cases:
            validate(unsafe, weakened)
            with self.assertRaises(SchemaValidationError):
                validate(unsafe, self.schema)
            with self.assertRaises(ValidationError):
                installation.InstallRequestV1.from_json(json.dumps(unsafe).encode())


if __name__ == "__main__":
    unittest.main()
