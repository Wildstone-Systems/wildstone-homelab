from __future__ import annotations

import copy
import json
import posixpath
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

import yaml

from yaml_contract import load_strict_authelia_yaml


PROJECT = Path(__file__).resolve().parents[1]
REPOSITORY = PROJECT.parents[1]
ROUTES = PROJECT / "routes.fixture.json"
COMPOSE = PROJECT / "compose.yaml"
CONFIG = PROJECT / "config" / "configuration.yml"
HOMARR = PROJECT / "homarr.oidc.fixture.json"
CADDY_ROUTES = REPOSITORY / "platform" / "caddy" / "routes.py"
IDENTITY_SECRET_NAMES = {
    "lldap_jwt_secret",
    "lldap_key_seed",
    "lldap_bind_password",
    "authelia_session_secret",
    "authelia_storage_encryption_key",
    "authelia_reset_password_jwt_secret",
    "authelia_oidc_hmac_secret",
    "authelia_oidc_jwks",
    "homarr_oidc_client_secret_digest",
}


def load_authelia_configuration() -> dict:
    return load_strict_authelia_yaml(CONFIG.read_text(encoding="utf-8"))


def run_route_validator(routes: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [sys.executable, str(CADDY_ROUTES), "validate", "--routes", str(routes)],
            cwd=REPOSITORY,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        raise AssertionError("Caddy route validator timed out") from None


def assert_routing_alias_contract(routes: dict, compose: dict) -> None:
    routing = compose.get("networks", {}).get("routing", {})
    if routing.get("external") is not True:
        raise AssertionError("routing network must remain external")

    required = {route["upstream"].rsplit(":", 1)[0] for route in routes["routes"]}
    claims: dict[str, set[str]] = {alias: set() for alias in required}
    for service_name, service in compose.get("services", {}).items():
        networks = service.get("networks", {})
        if isinstance(networks, list):
            if "routing" not in networks:
                continue
            attachment = {}
        elif isinstance(networks, dict) and "routing" in networks:
            attachment = networks.get("routing") or {}
            if not isinstance(attachment, dict):
                continue
        else:
            continue

        service_claims = {service_name, *attachment.get("aliases", [])}
        if "container_name" in service:
            container_name = service["container_name"]
            if not isinstance(container_name, str) or not container_name:
                raise AssertionError(
                    f"invalid routing container_name for service {service_name!r}"
                )
            service_claims.add(container_name)
        for alias in service_claims:
            if alias in claims:
                claims[alias].add(service_name)

    for alias, owners in claims.items():
        if not owners:
            raise AssertionError(f"routing alias drift: {alias!r} is not claimed")
        if len(owners) != 1:
            raise AssertionError(
                f"routing alias collision: {alias!r} is claimed by {', '.join(sorted(owners))}"
            )


def assert_homarr_secret_contract(homarr: dict, compose: dict) -> None:
    root = PurePosixPath("/run/wildstone/secrets/current/identity")
    projected = {
        key: value
        for key, value in homarr.items()
        if key.endswith("_file") and isinstance(value, str)
    }
    if not projected:
        raise AssertionError("Homarr contract documents no projected secret path")
    for key, value in projected.items():
        path = PurePosixPath(value)
        if (
            not path.is_absolute()
            or value.startswith("//")
            or posixpath.normpath(value) != value
            or any(part in {".", ".."} for part in value.split("/"))
        ):
            raise AssertionError(
                f"secret path must be a canonical absolute POSIX path: {key}={value}"
            )
        try:
            relative = path.relative_to(root)
        except ValueError as error:
            raise AssertionError(
                f"secret path escapes identity subtree: {key}={value}"
            ) from error
        if not relative.parts:
            raise AssertionError(f"secret path must name a file beneath identity: {key}")

    forbidden = "homarr_oidc_client_secret"
    forbidden_target = homarr["client_secret_file"]
    declared = set(compose.get("secrets", {}))
    mounted = {
        item if isinstance(item, str) else item.get("source")
        for service in compose.get("services", {}).values()
        for item in service.get("secrets", [])
    }
    mounted_targets = {
        item.get("target")
        for service in compose.get("services", {}).values()
        for item in service.get("secrets", [])
        if isinstance(item, dict)
    }
    if forbidden in declared or forbidden in mounted or forbidden_target in mounted_targets:
        raise AssertionError("identity Compose must not own Homarr's plaintext secret")
    if declared != IDENTITY_SECRET_NAMES:
        unexpected = sorted(declared - IDENTITY_SECRET_NAMES)
        missing = sorted(IDENTITY_SECRET_NAMES - declared)
        raise AssertionError(
            f"unexpected identity-owned secret contract: unexpected={unexpected}, missing={missing}"
        )


def assert_no_infrastructure_authority(
    routes: dict, configuration: dict, homarr: dict
) -> None:
    oidc = configuration["identity_providers"]["oidc"]
    inspected = json.dumps(
        {"routes": routes, "oidc": oidc, "homarr": homarr}, sort_keys=True
    ).lower()
    if "arcane" in inspected:
        raise AssertionError("Arcane leakage: identity and routing contracts must exclude Arcane")
    if {client["client_id"] for client in oidc["clients"]} != {"homarr"}:
        raise AssertionError("infrastructure authority: unexpected OIDC client")
    claim_tokens = {
        token.lower()
        for token in (
            list(homarr.get("claims", {}).keys())
            + list(homarr.get("claims", {}).values())
        )
    }
    if claim_tokens & {"admin", "is_admin", "role", "roles", "owner", "wildstone_owners"}:
        raise AssertionError("infrastructure authority: admin or role claim is forbidden")
    if homarr.get("authority_boundary") != "household_oidc_only":
        raise AssertionError("infrastructure authority: Homarr authority boundary widened")


def assert_oidc_client_contract(configuration: dict, homarr: dict) -> None:
    oidc = configuration["identity_providers"]["oidc"]
    clients = oidc["clients"]
    if len(clients) != 1:
        raise AssertionError("client drift: Homarr must be the sole OIDC client")
    client = clients[0]
    if homarr.get("client_id") != client.get("client_id"):
        raise AssertionError("client drift: Homarr and Authelia client IDs differ")
    if [homarr.get("callback_url")] != client.get("redirect_uris"):
        raise AssertionError("callback drift: Homarr callback and Authelia redirect differ")
    if homarr.get("scopes") != client.get("scopes"):
        raise AssertionError("scope drift: Homarr and Authelia scopes differ")
    if homarr.get("token_endpoint_auth_method") != client.get(
        "token_endpoint_auth_method"
    ):
        raise AssertionError("auth-method drift: token endpoint methods differ")
    if [homarr.get("flow")] != client.get("grant_types"):
        raise AssertionError("flow drift: Homarr and Authelia grant types differ")
    if homarr.get("response_type") != "code" or [homarr["response_type"]] != client.get(
        "response_types"
    ):
        raise AssertionError("response-type drift: Homarr and Authelia response types differ")
    if homarr.get("require_pkce") is not True or homarr["require_pkce"] != client.get(
        "require_pkce"
    ):
        raise AssertionError("PKCE drift: Homarr and Authelia must require PKCE")
    if (
        homarr.get("pkce_challenge_method") != "S256"
        or homarr["pkce_challenge_method"] != client.get("pkce_challenge_method")
    ):
        raise AssertionError(
            "PKCE method drift: Homarr and Authelia must use S256"
        )

    claims = homarr.get("claims")
    expected_claims = {
        "username": "preferred_username",
        "email": "email",
        "groups": "groups",
    }
    if isinstance(claims, dict) and claims.get("groups") != "groups":
        raise AssertionError("group attribute drift: Homarr must consume the groups claim")
    if claims != expected_claims:
        raise AssertionError("claim drift: Homarr contains an unsupported or missing claim")
    policy_name = client.get("claims_policy")
    issued_claims = oidc["claims_policies"][policy_name]["id_token"]
    expected_issued_claims = [
        "email",
        "email_verified",
        "preferred_username",
        "name",
        "groups",
    ]
    if issued_claims != expected_issued_claims or not set(claims.values()) <= set(
        issued_claims
    ):
        raise AssertionError("claim drift: Homarr claims are not issued by Authelia")


def assert_issuer_contract(routes: dict, configuration: dict, homarr: dict) -> None:
    auth_routes = [
        route for route in routes["routes"] if route["upstream"] == "wildstone-auth:9091"
    ]
    if len(auth_routes) != 1:
        raise AssertionError("issuer drift: expected exactly one Authelia route")
    route_issuer = f"https://{auth_routes[0]['host']}"
    cookie_issuers = {
        cookie["authelia_url"] for cookie in configuration["session"]["cookies"]
    }
    if cookie_issuers != {route_issuer} or homarr.get("issuer") != route_issuer:
        raise AssertionError(
            "issuer drift: the Caddy route, Authelia URL, and Homarr issuer must match"
        )


class IntegrationContractTests(unittest.TestCase):
    def test_route_validator_timeout_is_bounded_and_redacted(self) -> None:
        timeout = subprocess.TimeoutExpired(
            cmd=["sensitive-command"],
            timeout=999,
            output="sensitive-output",
            stderr="sensitive-error",
        )
        with mock.patch.object(subprocess, "run", side_effect=timeout) as run:
            with self.assertRaisesRegex(
                AssertionError, "^Caddy route validator timed out$"
            ) as raised:
                run_route_validator(ROUTES)

        self.assertNotIn("sensitive", str(raised.exception))
        self.assertEqual(sys.executable, run.call_args.args[0][0])
        self.assertEqual(5, run.call_args.kwargs["timeout"])

    def test_route_fixture_passes_the_real_caddy_validator(self) -> None:
        result = run_route_validator(ROUTES)

        self.assertEqual(
            0,
            result.returncode,
            msg=f"Caddy rejected the identity route fixture: {result.stderr or result.stdout}",
        )

        sabotaged = json.loads(ROUTES.read_text(encoding="utf-8"))
        sabotaged["routes"].append(
            {
                "name": "collision",
                "host": sabotaged["routes"][0]["host"],
                "upstream": "collision:9091",
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            collision = Path(temporary) / "routes.json"
            collision.write_text(json.dumps(sabotaged), encoding="utf-8")
            rejected = run_route_validator(collision)
        self.assertNotEqual(0, rejected.returncode, msg="route collision was accepted")
        self.assertIn("duplicate route host", rejected.stderr)

    def test_auth_route_has_the_exact_private_upstream(self) -> None:
        document = json.loads(ROUTES.read_text(encoding="utf-8"))

        self.assertEqual(
            [
                {
                    "name": "auth",
                    "host": "auth.wildstone.home.arpa",
                    "upstream": "wildstone-auth:9091",
                }
            ],
            document["routes"],
            msg="identity routing must contain only the explicit Authelia route",
        )

    def test_every_route_alias_has_one_owner_on_the_external_routing_network(self) -> None:
        routes = json.loads(ROUTES.read_text(encoding="utf-8"))
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))

        assert_routing_alias_contract(routes, compose)
        self.assertEqual(
            ["wildstone-auth"],
            compose["services"]["authelia"]["networks"]["routing"]["aliases"],
        )

        drifted = copy.deepcopy(compose)
        drifted["services"]["authelia"]["networks"]["routing"]["aliases"] = []
        with self.assertRaisesRegex(AssertionError, "routing alias drift"):
            assert_routing_alias_contract(routes, drifted)

        collided = copy.deepcopy(compose)
        collided["services"]["lldap"]["networks"] = {
            "identity": {},
            "routing": {"aliases": ["wildstone-auth"]},
        }
        with self.assertRaisesRegex(AssertionError, "routing alias collision"):
            assert_routing_alias_contract(routes, collided)

    def test_routed_service_name_is_an_implicit_alias_claim(self) -> None:
        routes = json.loads(ROUTES.read_text(encoding="utf-8"))
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        compose["services"]["wildstone-auth"] = {
            "networks": {"routing": {}},
        }

        with self.assertRaisesRegex(AssertionError, "routing alias collision"):
            assert_routing_alias_contract(routes, compose)

        sole_owner = copy.deepcopy(compose)
        sole_owner["services"].pop("wildstone-auth")
        sole_owner["services"]["wildstone-auth"] = sole_owner["services"].pop("authelia")
        assert_routing_alias_contract(routes, sole_owner)

    def test_routed_container_name_is_an_alias_claim_and_must_be_well_formed(self) -> None:
        routes = json.loads(ROUTES.read_text(encoding="utf-8"))
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))

        collided = copy.deepcopy(compose)
        collided["services"]["lldap"]["container_name"] = "wildstone-auth"
        collided["services"]["lldap"]["networks"] = ["identity", "routing"]
        with self.assertRaisesRegex(AssertionError, "routing alias collision"):
            assert_routing_alias_contract(routes, collided)

        for malformed in ("", 42, ["wildstone-auth"]):
            with self.subTest(container_name=malformed):
                invalid = copy.deepcopy(compose)
                invalid["services"]["authelia"]["container_name"] = malformed
                with self.assertRaisesRegex(
                    AssertionError, "invalid routing container_name"
                ):
                    assert_routing_alias_contract(routes, invalid)

    def test_lldap_has_no_route_or_routing_network_attachment(self) -> None:
        routes = json.loads(ROUTES.read_text(encoding="utf-8"))["routes"]
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        lldap = compose["services"]["lldap"]

        self.assertNotIn("routing", lldap["networks"])
        self.assertFalse(
            any("lldap" in route["upstream"].rsplit(":", 1)[0] for route in routes),
            msg="LLDAP must never be exposed through Caddy",
        )

        internal_alias = copy.deepcopy(compose)
        internal_alias["services"]["lldap"]["networks"] = {
            "identity": {"aliases": ["household-directory"]},
        }
        internal_lldap = internal_alias["services"]["lldap"]
        assert_routing_alias_contract({"routes": routes}, internal_alias)
        self.assertNotIn("routing", internal_lldap["networks"])

        exposed = copy.deepcopy(compose)
        exposed["services"]["lldap"]["networks"] = {
            "identity": {},
            "routing": {"aliases": ["wildstone-auth"]},
        }
        with self.assertRaisesRegex(AssertionError, "routing alias collision"):
            assert_routing_alias_contract({"routes": routes}, exposed)

    def test_homarr_issuer_equals_the_authelia_route(self) -> None:
        routes = json.loads(ROUTES.read_text(encoding="utf-8"))
        configuration = load_authelia_configuration()
        homarr = json.loads(HOMARR.read_text(encoding="utf-8"))

        assert_issuer_contract(routes, configuration, homarr)

        drifted = copy.deepcopy(homarr)
        drifted["issuer"] = "https://drifted.wildstone.home.arpa"
        with self.assertRaisesRegex(AssertionError, "issuer drift"):
            assert_issuer_contract(routes, configuration, drifted)

    def test_homarr_client_callback_scopes_auth_method_and_claims_match(self) -> None:
        configuration = load_authelia_configuration()
        homarr = json.loads(HOMARR.read_text(encoding="utf-8"))

        assert_oidc_client_contract(configuration, homarr)

        sabotages = (
            ("callback drift", "callback_url", "https://drifted.wildstone.home.arpa/callback"),
            ("scope drift", "scopes", ["openid", "profile"]),
            ("auth-method drift", "token_endpoint_auth_method", "client_secret_post"),
        )
        for message, field, value in sabotages:
            with self.subTest(field=field):
                drifted = copy.deepcopy(homarr)
                drifted[field] = value
                with self.assertRaisesRegex(AssertionError, message):
                    assert_oidc_client_contract(configuration, drifted)

        invented = copy.deepcopy(homarr)
        invented["claims"]["admin"] = "is_admin"
        with self.assertRaisesRegex(AssertionError, "claim drift"):
            assert_oidc_client_contract(configuration, invented)

        wrong_group = copy.deepcopy(homarr)
        wrong_group["claims"]["groups"] = "roles"
        with self.assertRaisesRegex(AssertionError, "group attribute drift"):
            assert_oidc_client_contract(configuration, wrong_group)

    def test_homarr_response_type_and_pkce_match_authelia(self) -> None:
        configuration = load_authelia_configuration()
        homarr = json.loads(HOMARR.read_text(encoding="utf-8"))

        homarr_sabotages = (
            ("PKCE drift", "require_pkce", False),
            ("PKCE drift", "require_pkce", None),
            ("PKCE method drift", "pkce_challenge_method", "plain"),
            ("PKCE method drift", "pkce_challenge_method", None),
            ("response-type drift", "response_type", "token"),
            ("response-type drift", "response_type", None),
        )
        for message, field, value in homarr_sabotages:
            with self.subTest(side="Homarr", field=field, value=value):
                drifted = copy.deepcopy(homarr)
                if value is None:
                    drifted.pop(field, None)
                else:
                    drifted[field] = value
                with self.assertRaisesRegex(AssertionError, message):
                    assert_oidc_client_contract(configuration, drifted)

        authelia_sabotages = (
            ("PKCE drift", "require_pkce", False),
            ("PKCE method drift", "pkce_challenge_method", "plain"),
            ("response-type drift", "response_types", ["token"]),
        )
        for message, field, value in authelia_sabotages:
            with self.subTest(side="Authelia", field=field):
                drifted = copy.deepcopy(configuration)
                drifted["identity_providers"]["oidc"]["clients"][0][field] = value
                with self.assertRaisesRegex(AssertionError, message):
                    assert_oidc_client_contract(drifted, homarr)

    def test_arcane_and_infrastructure_authority_are_absent(self) -> None:
        routes = json.loads(ROUTES.read_text(encoding="utf-8"))
        configuration = load_authelia_configuration()
        homarr = json.loads(HOMARR.read_text(encoding="utf-8"))

        assert_no_infrastructure_authority(routes, configuration, homarr)

        leaked = copy.deepcopy(routes)
        leaked["routes"].append(
            {
                "name": "arcane",
                "host": "arcane.wildstone.home.arpa",
                "upstream": "arcane:3552",
            }
        )
        with self.assertRaisesRegex(AssertionError, "Arcane leakage"):
            assert_no_infrastructure_authority(leaked, configuration, homarr)

        widened = copy.deepcopy(homarr)
        widened["claims"]["admin"] = "is_admin"
        with self.assertRaisesRegex(AssertionError, "admin or role claim"):
            assert_no_infrastructure_authority(routes, configuration, widened)

    def test_homarr_secret_paths_stay_beneath_identity_and_out_of_compose(self) -> None:
        homarr = json.loads(HOMARR.read_text(encoding="utf-8"))
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))

        assert_homarr_secret_contract(homarr, compose)

        escaped = copy.deepcopy(homarr)
        escaped["client_secret_file"] = (
            "/run/wildstone/secrets/current/identity-escape/homarr-secret"
        )
        with self.assertRaisesRegex(AssertionError, "secret path escapes identity subtree"):
            assert_homarr_secret_contract(escaped, compose)

        noncanonical_paths = (
            "/run/wildstone/secrets/current/identity/../homarr-secret",
            "/run/wildstone/secrets/current/identity/subdir/../../homarr-secret",
            "run/wildstone/secrets/current/identity/homarr-secret",
            "/run/wildstone/secrets/current/identity/./homarr-secret",
            "/run/wildstone/secrets/current//identity/homarr-secret",
        )
        for path in noncanonical_paths:
            with self.subTest(path=path):
                drifted = copy.deepcopy(homarr)
                drifted["client_secret_file"] = path
                with self.assertRaisesRegex(AssertionError, "canonical absolute POSIX path"):
                    assert_homarr_secret_contract(drifted, compose)

        plaintext_owned = copy.deepcopy(compose)
        plaintext_owned["secrets"]["homarr_oidc_client_secret"] = {
            "file": "/dev/null"
        }
        with self.assertRaisesRegex(AssertionError, "must not own Homarr's plaintext secret"):
            assert_homarr_secret_contract(homarr, plaintext_owned)

    def test_plaintext_homarr_target_is_forbidden_for_renamed_sources(self) -> None:
        homarr = json.loads(HOMARR.read_text(encoding="utf-8"))
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        compose["services"]["authelia"]["secrets"].append(
            {
                "source": "renamed_provider_secret",
                "target": homarr["client_secret_file"],
            }
        )

        with self.assertRaisesRegex(AssertionError, "must not own Homarr's plaintext secret"):
            assert_homarr_secret_contract(homarr, compose)

    def test_identity_secret_allowlist_rejects_renamed_source_and_target(self) -> None:
        homarr = json.loads(HOMARR.read_text(encoding="utf-8"))
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        compose["secrets"]["renamed_provider_secret"] = {"file": "/dev/null"}
        compose["services"]["authelia"]["secrets"].append(
            {
                "source": "renamed_provider_secret",
                "target": "/run/wildstone/secrets/current/identity/renamed-digest",
            }
        )

        with self.assertRaisesRegex(AssertionError, "unexpected identity-owned secret"):
            assert_homarr_secret_contract(homarr, compose)


if __name__ == "__main__":
    unittest.main()
