"""Tests for the Compose-first project contract.

Run: python3 -m unittest tools.architecture.test_check_compose -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import check_compose as cc  # noqa: E402

DIGEST = "sha256:66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4"


class Fixture:
    def __init__(self, test: unittest.TestCase):
        self._dir = tempfile.TemporaryDirectory()
        test.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.project = self.root / "catalog" / "example"
        self.project.mkdir(parents=True)

    def write_project(self) -> None:
        (self.project / "compose.yaml").write_text(
            f"""services:
  fixture:
    image: docker.io/library/busybox@{DIGEST}
    command: [\"sleep\", \"infinity\"]
    environment:
      FIXTURE_MODE: ${{FIXTURE_MODE:?set by compose.fixture.env}}
    volumes:
      - type: bind
        source: ${{STATE_PATH:?set by compose.fixture.env}}
        target: /var/lib/fixture
        bind:
          create_host_path: false
      - type: bind
        source: ${{MEDIA_PATH:?set by compose.fixture.env}}
        target: /media
        read_only: true
        bind:
          create_host_path: false
    secrets:
      - fixture_token
secrets:
  fixture_token:
    file: ${{FIXTURE_TOKEN_FILE:?set by compose.fixture.env}}
""",
            encoding="utf-8",
        )
        (self.project / "compose.fixture.env").write_text(
            "FIXTURE_MODE=validation\nSTATE_PATH=/tmp/wildstone-fixture/state\n"
            "MEDIA_PATH=/tmp/wildstone-fixture/media\nFIXTURE_TOKEN_FILE=/dev/null\n",
            encoding="utf-8",
        )
        (self.project / "compose.contract.json").write_text(
            json.dumps(
                {
                    "persistence": [{"service": "fixture", "source": "/tmp/wildstone-fixture/state", "target": "/var/lib/fixture"}],
                    "secrets": [{"service": "fixture", "name": "fixture_token"}],
                    "media": [{"service": "fixture", "source": "/tmp/wildstone-fixture/media", "target": "/media"}],
                    "published_ports": [],
                }
            ),
            encoding="utf-8",
        )


class ComposeValidationTests(unittest.TestCase):
    def test_contract_binds_require_exact_source_and_fail_closed_long_syntax(self):
        contract = {
            "persistence": [{"service": "app", "source": "/srv/state", "target": "/config"}],
            "media": [{"service": "app", "source": "/srv/media", "target": "/media"}],
            "secrets": [],
            "published_ports": [],
        }
        safe = {
            "services": {"app": {
                "image": f"docker.io/library/busybox@{DIGEST}",
                "volumes": [
                    {"type": "bind", "source": "/srv/state", "target": "/config", "bind": {"create_host_path": False}},
                    {"type": "bind", "source": "/srv/media", "target": "/media", "read_only": True, "bind": {"create_host_path": False}},
                ],
            }},
        }
        self.assertEqual(cc.validate_model("fixture", safe, contract), [])
        for target in ("/config", "/media"):
            for mutation in ("missing-bind", "true", "wrong-source", "volume", "duplicate"):
                with self.subTest(target=target, mutation=mutation):
                    model = json.loads(json.dumps(safe))
                    mount = next(item for item in model["services"]["app"]["volumes"] if item["target"] == target)
                    if mutation == "missing-bind":
                        mount.pop("bind")
                    elif mutation == "true":
                        mount["bind"]["create_host_path"] = True
                    elif mutation == "wrong-source":
                        mount["source"] += "-wrong"
                    elif mutation == "volume":
                        mount["type"] = "volume"
                    else:
                        model["services"]["app"]["volumes"].append(dict(mount))
                    reasons = [item.reason for item in cc.validate_model("fixture", model, contract)]
                    self.assertTrue(any("fail-closed bind" in reason for reason in reasons), reasons)

    def test_exactly_allowlisted_published_port_is_allowed(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "    command: [\"sleep\", \"infinity\"]\n",
                "    command: [\"sleep\", \"infinity\"]\n    ports: [\"127.0.0.1:18080:8080/tcp\"]\n",
            ),
            encoding="utf-8",
        )
        contract = fixture.project / "compose.contract.json"
        value = json.loads(contract.read_text(encoding="utf-8"))
        value["published_ports"] = [{"service": "fixture", "target": 8080, "protocol": "tcp"}]
        contract.write_text(json.dumps(value), encoding="utf-8")

        self.assertEqual(cc.check_repository(fixture.root), [])

    def test_undeclared_published_port_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "    command: [\"sleep\", \"infinity\"]\n",
                "    command: [\"sleep\", \"infinity\"]\n    ports: [\"127.0.0.1:18080:8080/tcp\"]\n",
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("undeclared published port" in value for value in found), found)

    def test_published_port_protocol_must_match_allowlist(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "    command: [\"sleep\", \"infinity\"]\n",
                "    command: [\"sleep\", \"infinity\"]\n    ports: [\"127.0.0.1:18080:8080/tcp\"]\n",
            ),
            encoding="utf-8",
        )
        contract = fixture.project / "compose.contract.json"
        value = json.loads(contract.read_text(encoding="utf-8"))
        value["published_ports"] = [{"service": "fixture", "target": 8080, "protocol": "udp"}]
        contract.write_text(json.dumps(value), encoding="utf-8")

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("undeclared published port" in value for value in found), found)

    def test_alternate_compose_filenames_are_rejected(self):
        fixture = Fixture(self)
        for index, filename in enumerate(("compose.yml", "docker-compose.yaml", "docker-compose.yml")):
            project = fixture.root / "platform" / f"alternate-{index}"
            project.mkdir(parents=True)
            (project / filename).write_text("services: {}\n", encoding="utf-8")

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertEqual(len(found), 3, found)
        for filename in ("compose.yml", "docker-compose.yaml", "docker-compose.yml"):
            self.assertTrue(any(filename in value and "unsupported" in value for value in found), found)

    def test_valid_project_passes(self):
        fixture = Fixture(self)
        fixture.write_project()

        self.assertEqual(cc.check_repository(fixture.root), [])

    def test_render_ignores_callers_interpolation_environment(self):
        fixture = Fixture(self)
        fixture.write_project()

        with mock.patch.dict(os.environ, {"FIXTURE_MODE": "from-callers-shell"}):
            model, error = cc.render_project(fixture.project)

        self.assertIsNone(error)
        self.assertEqual(model["services"]["fixture"]["environment"]["FIXTURE_MODE"], "validation")

    def test_mutable_image_tag_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                f"docker.io/library/busybox@{DIGEST}", "docker.io/library/busybox:1.37.0"
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("immutable sha256 digest" in value for value in found), found)

    def test_unresolved_variable_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        env = fixture.project / "compose.fixture.env"
        env.write_text(
            env.read_text(encoding="utf-8").replace("FIXTURE_MODE=validation\n", ""),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("unresolved variable FIXTURE_MODE" in value for value in found), found)

    def test_interpolation_documented_only_in_yaml_comment_is_allowed(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            "# Set ${DEPLOY_HOST} in the production environment.\n"
            + compose.read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        self.assertEqual(cc.check_repository(fixture.root), [])

    def test_unresolved_unbraced_variable_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n",
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n"
                "      UNBRACED_VALUE: $UNSET_VALUE\n",
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("unresolved variable UNSET_VALUE" in value for value in found), found)

    def test_unresolved_nested_default_variable_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n",
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n"
                "      NESTED_VALUE: ${OUTER:-${INNER}}\n",
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("unresolved variable INNER" in value for value in found), found)

    def test_escaped_and_defaulted_interpolation_is_allowed(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n",
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n"
                "      LITERAL_VALUE: $${NOT_INTERPOLATED}\n"
                "      DEFAULT_VALUE: ${UNSET_DEFAULT:-safe}\n"
                "      ALTERNATE_VALUE: ${UNSET_ALTERNATE:+safe}\n",
            ),
            encoding="utf-8",
        )

        self.assertEqual(cc.check_repository(fixture.root), [])

    def test_plaintext_fixture_secret_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        env = fixture.project / "compose.fixture.env"
        env.write_text(env.read_text(encoding="utf-8") + "API_TOKEN=plaintext-value\n", encoding="utf-8")

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("plaintext secret-like fixture value API_TOKEN" in value for value in found), found)

    def test_credential_url_only_in_fixture_is_rejected_without_leaking_value(self):
        fixture = Fixture(self)
        fixture.write_project()
        env = fixture.project / "compose.fixture.env"
        secret_url = "postgresql://fixture:fixture-password@example.invalid/fixture"
        env.write_text(
            env.read_text(encoding="utf-8") + f'UNUSED_DATABASE_URI="{secret_url}"\n',
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("plaintext credential-bearing fixture value UNUSED_DATABASE_URI" in value for value in found), found)
        self.assertFalse(any(secret_url in value for value in found), found)

    def test_required_persistence_target_is_rejected_when_missing(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        block = """      - type: bind
        source: ${STATE_PATH:?set by compose.fixture.env}
        target: /var/lib/fixture
        bind:
          create_host_path: false
"""
        compose.write_text(text.replace(block, ""), encoding="utf-8")

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("contract persistence target /var/lib/fixture requires one exact fail-closed bind" in value for value in found), found)

    def test_required_persistence_target_rejects_tmpfs(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        bind = """      - type: bind
        source: ${STATE_PATH:?set by compose.fixture.env}
        target: /var/lib/fixture
        bind:
          create_host_path: false
"""
        tmpfs = """      - type: tmpfs
        target: /var/lib/fixture
"""
        compose.write_text(text.replace(bind, tmpfs), encoding="utf-8")

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("contract persistence target /var/lib/fixture requires one exact fail-closed bind" in value for value in found), found)

    def test_required_service_secret_reference_is_rejected_when_missing(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        compose.write_text(text.replace("    secrets:\n      - fixture_token\n", ""), encoding="utf-8")

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("required secret fixture_token" in value for value in found), found)

    def test_fixture_secret_file_must_use_dev_null(self):
        fixture = Fixture(self)
        fixture.write_project()
        env = fixture.project / "compose.fixture.env"
        env.write_text(
            env.read_text(encoding="utf-8").replace(
                "FIXTURE_TOKEN_FILE=/dev/null",
                "FIXTURE_TOKEN_FILE=/tmp/plaintext-secret.txt",
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("fixture secret fixture_token must use /dev/null" in value for value in found), found)

    def test_every_declared_secret_gets_fixture_safety_validation(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        text = text.replace(
            "    secrets:\n      - fixture_token\n",
            "    secrets:\n      - fixture_token\n      - extra_secret\n",
        )
        text += "  extra_secret:\n    file: /tmp/plaintext-extra-secret.txt\n"
        compose.write_text(text, encoding="utf-8")

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("fixture secret extra_secret must use /dev/null" in value for value in found), found)

    def test_writable_catalog_media_mount_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace("        read_only: true\n", ""),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("contract media target /media requires one exact fail-closed bind" in value for value in found), found)

    def test_catalog_media_volume_mount_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        bind = """      - type: bind
        source: ${MEDIA_PATH:?set by compose.fixture.env}
        target: /media
        read_only: true
        bind:
          create_host_path: false
"""
        volume = """      - type: volume
        source: fixture-media
        target: /media
        read_only: true
"""
        compose.write_text(text.replace(bind, volume) + "volumes:\n  fixture-media:\n", encoding="utf-8")

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("contract media target /media requires one exact fail-closed bind" in value for value in found), found)

    def test_catalog_media_bind_must_disable_host_path_creation(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "          create_host_path: false\n",
                "          create_host_path: true\n",
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("contract media target /media requires one exact fail-closed bind" in value for value in found), found)

    def test_catalog_media_bind_without_options_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "        bind:\n          create_host_path: false\n",
                "",
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("contract media target /media requires one exact fail-closed bind" in value for value in found), found)

    def test_missing_contract_is_reported_without_crashing(self):
        fixture = Fixture(self)
        fixture.write_project()
        (fixture.project / "compose.contract.json").unlink()

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("missing required compose.contract.json" in value for value in found), found)

    def test_malformed_contract_is_reported_without_crashing(self):
        fixture = Fixture(self)
        fixture.write_project()
        (fixture.project / "compose.contract.json").write_text("{not json}\n", encoding="utf-8")

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("invalid compose.contract.json" in value for value in found), found)

    def test_published_port_protocol_container_types_are_rejected_without_crashing(self):
        for protocol in (["tcp"], {"name": "tcp"}):
            with self.subTest(protocol=protocol):
                fixture = Fixture(self)
                fixture.write_project()
                contract = fixture.project / "compose.contract.json"
                value = json.loads(contract.read_text(encoding="utf-8"))
                value["published_ports"] = [
                    {"service": "fixture", "target": 8080, "protocol": protocol}
                ]
                contract.write_text(json.dumps(value), encoding="utf-8")

                found = [str(v) for v in cc.check_repository(fixture.root)]

                self.assertTrue(
                    any("invalid compose.contract.json published_ports entry" in item for item in found),
                    found,
                )

    def test_missing_fixture_environment_is_reported(self):
        fixture = Fixture(self)
        fixture.write_project()
        (fixture.project / "compose.fixture.env").unlink()

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("missing required compose.fixture.env" in value for value in found), found)

    def test_plaintext_secret_in_rendered_environment_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n",
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n      API_TOKEN: plaintext-value\n",
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("plaintext secret-like environment API_TOKEN" in value for value in found), found)

    def test_password_in_rendered_credential_urls_is_rejected_without_leaking_values(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        secret_urls = (
            "postgresql://fixture:***@example.invalid/fixture",
            "mysql://fixture:***@example.invalid/fixture",
            "postgresql://fixture:***@example.invalid/uri-fixture",
        )
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n",
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n"
                f"      DATABASE_URL: {secret_urls[0]}\n"
                f"      DSN: {secret_urls[1]}\n"
                f"      DATABASE_URI: {secret_urls[2]}\n",
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        for name in ("DATABASE_URL", "DSN", "DATABASE_URI"):
            self.assertTrue(
                any(f"plaintext credential-bearing URL environment {name}" in value for value in found),
                found,
            )
        self.assertFalse(any(secret in value for secret in secret_urls for value in found), found)

    def test_password_in_libpq_dsn_is_rejected_without_leaking_value(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        secret_dsn = "host=db.example.invalid user=fixture password=fixture-password dbname=fixture"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n",
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n"
                f'      DATABASE_DSN: "{secret_dsn}"\n',
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("plaintext credential-bearing URL environment DATABASE_DSN" in value for value in found), found)
        self.assertFalse(any(secret_dsn in value for value in found), found)

    def test_exact_sensitive_environment_names_are_rejected_without_leaking_values(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        secret_values = (
            "credential-value",
            "credentials-value",
            "private-key-value",
            "aws-value",
            "secret-key-base-value",
        )
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n",
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n"
                f"      CREDENTIAL: {secret_values[0]}\n"
                f"      CREDENTIALS: {secret_values[1]}\n"
                f"      PRIVATE_KEY: {secret_values[2]}\n"
                f"      AWS_SECRET_ACCESS_KEY: {secret_values[3]}\n"
                f"      SECRET_KEY_BASE: {secret_values[4]}\n",
            ),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]

        for name in (
            "CREDENTIAL",
            "CREDENTIALS",
            "PRIVATE_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "SECRET_KEY_BASE",
        ):
            self.assertTrue(any(f"plaintext secret-like environment {name}" in value for value in found), found)
        self.assertFalse(any(secret in value for secret in secret_values for value in found), found)

    def test_sensitive_file_environment_paths_are_allowed(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n",
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n"
                "      CREDENTIALS_FILE: /run/secrets/credentials\n"
                "      PRIVATE_KEY_FILE: /run/secrets/private-key\n"
                "      DATABASE_URL_FILE: /run/secrets/database-url\n",
            ),
            encoding="utf-8",
        )

        self.assertEqual(cc.check_repository(fixture.root), [])

    def test_contract_entry_missing_required_field_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        (fixture.project / "compose.contract.json").write_text(
            json.dumps({"persistence": [{"target": "/data"}], "secrets": [], "media": []}),
            encoding="utf-8",
        )

        found = [str(v) for v in cc.check_repository(fixture.root)]
        self.assertTrue(any("invalid compose.contract.json persistence entry" in value for value in found), found)

    def test_nondeterministic_normalized_render_is_rejected(self):
        fixture = Fixture(self)
        fixture.write_project()
        model, error = cc.render_project(fixture.project)
        self.assertIsNone(error)
        changed = json.loads(json.dumps(model))
        changed["name"] = "different"

        with mock.patch.object(
            cc,
            "render_project",
            side_effect=[(model, None), (changed, None)],
        ):
            found = [str(v) for v in cc.check_repository(fixture.root)]

        self.assertTrue(any("normalized render is not deterministic" in value for value in found), found)

    def test_non_secret_token_endpoint_is_allowed(self):
        fixture = Fixture(self)
        fixture.write_project()
        compose = fixture.project / "compose.yaml"
        compose.write_text(
            compose.read_text(encoding="utf-8").replace(
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n",
                "      FIXTURE_MODE: ${FIXTURE_MODE:?set by compose.fixture.env}\n"
                "      TOKEN_ENDPOINT: https://example.invalid/token\n",
            ),
            encoding="utf-8",
        )

        self.assertEqual(cc.check_repository(fixture.root), [])


if __name__ == "__main__":
    unittest.main()
