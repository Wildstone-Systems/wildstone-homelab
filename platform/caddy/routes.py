#!/usr/bin/env python3
"""Validate and render explicit Wildstone Caddy routes."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

MAX_MANIFEST_BYTES = 1_048_576
MAX_DOCKER_METADATA_BYTES = 4_194_304
MAX_ATTACHED_CONTAINERS = 256
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
PRIVATE_IPV4_NETWORKS = tuple(
    ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


class ManifestError(ValueError):
    """A route manifest is invalid."""


def validate_ingress_address(
    value: str, *, allow_test_loopback: bool = False
) -> ipaddress.IPv4Address:
    """Require an explicit RFC 1918 IPv4 ingress address."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError as error:
        raise ManifestError("ingress address must be an explicit private IPv4 unicast address") from error
    if not isinstance(address, ipaddress.IPv4Address):
        raise ManifestError("ingress address must be an explicit private IPv4 unicast address")
    if allow_test_loopback and address.is_loopback:
        return address
    if not any(address in network for network in PRIVATE_IPV4_NETWORKS):
        raise ManifestError("ingress address must be an explicit private IPv4 unicast address")
    return address


@dataclass(frozen=True)
class Route:
    name: str
    host: str
    upstream: str


@dataclass(frozen=True)
class Manifest:
    schema_version: int
    certificate_mode: str
    routes: tuple[Route, ...]


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document: dict[str, object] = {}
    for key, value in pairs:
        if key in document:
            raise ManifestError(f"duplicate JSON key {key!r}")
        document[key] = value
    return document


def _read_document(path: Path) -> object:
    try:
        with path.open("rb") as stream:
            payload = stream.read(MAX_MANIFEST_BYTES + 1)
    except OSError as error:
        raise ManifestError("cannot read route manifest") from error
    if len(payload) > MAX_MANIFEST_BYTES:
        raise ManifestError("route manifest exceeds size limit")
    try:
        text = payload.decode("utf-8")
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ManifestError(f"invalid JSON constant {value}")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ManifestError("route manifest is not strict UTF-8 JSON") from error


def _is_dns_name(value: str) -> bool:
    if value != value.lower() or value.endswith(".") or len(value) > 253:
        return False
    labels = value.split(".")
    return len(labels) >= 2 and all(DNS_LABEL.fullmatch(label) for label in labels)


def _is_docker_alias(value: str) -> bool:
    if value != value.lower() or value.endswith(".") or len(value) > 253:
        return False
    labels = value.split(".")
    return bool(labels) and all(DNS_LABEL.fullmatch(label) for label in labels)


def _is_ip_literal(value: str) -> bool:
    labels = value.split(".")
    return len(labels) == 4 and all(label.isascii() and label.isdigit() for label in labels)


def _validate_route(entry: object) -> Route:
    if not isinstance(entry, dict) or set(entry) != {"name", "host", "upstream"}:
        raise ManifestError("route fields do not match schema version 1")
    if not all(isinstance(entry[field], str) and entry[field] for field in entry):
        raise ManifestError("route fields must be non-empty strings")
    name = entry["name"]
    host = entry["host"]
    upstream = entry["upstream"]
    assert isinstance(name, str) and isinstance(host, str) and isinstance(upstream, str)
    if NAME.fullmatch(name) is None:
        raise ManifestError("route name must be a lowercase DNS-style slug")
    if not _is_dns_name(host) or _is_ip_literal(host):
        raise ManifestError("route host must be a canonical explicit DNS name")
    alias, separator, port_text = upstream.rpartition(":")
    if (
        separator != ":"
        or not _is_docker_alias(alias)
        or _is_ip_literal(alias)
        or not port_text.isascii()
        or not port_text.isdigit()
    ):
        raise ManifestError("route upstream must be a Docker DNS alias and explicit port")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ManifestError("route upstream port must be between 1 and 65535")
    return Route(name=name, host=host, upstream=f"{alias}:{port}")


def load_manifest(path: Path) -> Manifest:
    """Load and strictly validate a versioned route manifest."""
    document = _read_document(path)
    if not isinstance(document, dict):
        raise ManifestError("route manifest must be an object")
    expected = {"schema_version", "certificate_mode", "routes"}
    if set(document) != expected:
        raise ManifestError("route manifest fields do not match schema version 1")
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ManifestError("unsupported route manifest schema version")
    if document["certificate_mode"] != "internal":
        raise ManifestError("unsupported certificate mode")
    entries = document["routes"]
    if not isinstance(entries, list) or not entries:
        raise ManifestError("routes must be a non-empty array")
    loaded = tuple(_validate_route(entry) for entry in entries)
    names: set[str] = set()
    hosts: set[str] = set()
    for route in loaded:
        if route.name in names:
            raise ManifestError("duplicate route name")
        if route.host in hosts:
            raise ManifestError("duplicate route host")
        names.add(route.name)
        hosts.add(route.host)
    return Manifest(1, "internal", loaded)


def _docker_json(command: list[str]) -> object:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ManifestError("cannot inspect Docker routing metadata") from error
    if result.returncode or len(result.stdout.encode("utf-8")) > MAX_DOCKER_METADATA_BYTES:
        raise ManifestError("cannot inspect Docker routing metadata")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ManifestError("cannot inspect Docker routing metadata") from error


def check_network_alias_collisions(manifest: Manifest, network: str) -> None:
    """Refuse ambiguous upstream aliases on one selected Docker network."""
    network_metadata = _docker_json(["docker", "network", "inspect", network])
    if not isinstance(network_metadata, list) or len(network_metadata) != 1:
        raise ManifestError("cannot inspect Docker routing metadata")
    network_entry = network_metadata[0]
    if not isinstance(network_entry, dict) or not isinstance(network_entry.get("Containers"), dict):
        raise ManifestError("cannot inspect Docker routing metadata")
    container_ids = sorted(network_entry["Containers"])
    if len(container_ids) > MAX_ATTACHED_CONTAINERS:
        raise ManifestError("Docker routing network exceeds container inspection limit")
    if not container_ids:
        return
    container_metadata = _docker_json(["docker", "inspect", *container_ids])
    if not isinstance(container_metadata, list) or len(container_metadata) != len(container_ids):
        raise ManifestError("cannot inspect Docker routing metadata")
    wanted = {route.upstream.rpartition(":")[0] for route in manifest.routes}
    claims: dict[str, set[str]] = {alias: set() for alias in wanted}
    for container in container_metadata:
        if not isinstance(container, dict):
            raise ManifestError("cannot inspect Docker routing metadata")
        name = container.get("Name")
        networks = container.get("NetworkSettings", {}).get("Networks", {})
        endpoint = networks.get(network) if isinstance(networks, dict) else None
        aliases = endpoint.get("Aliases") if isinstance(endpoint, dict) else None
        if not isinstance(name, str) or not isinstance(aliases, list):
            raise ManifestError("cannot inspect Docker routing metadata")
        for alias in wanted.intersection(item for item in aliases if isinstance(item, str)):
            claims[alias].add(name.removeprefix("/"))
    collisions = {alias: sorted(names) for alias, names in claims.items() if len(names) > 1}
    if collisions:
        alias = sorted(collisions)[0]
        raise ManifestError(
            f"Docker network alias {alias!r} is claimed by multiple containers: "
            + ", ".join(collisions[alias])
        )


def render_caddyfile(manifest: Manifest) -> str:
    """Render deterministic Caddy configuration with no fallback upstream."""
    sections = [
        "{\n"
        "\tadmin 127.0.0.1:2019\n"
        "\tskip_install_trust\n"
        "\tservers {\n"
        "\t\tstrict_sni_host on\n"
        "\t}\n"
        "}",
        "http://127.0.0.1:8080 {\n"
        "\t@health path /healthz\n"
        "\trespond @health 200\n"
        "\trespond 404\n"
        "}",
        "http:// {\n\trespond 404\n}",
    ]
    for route in sorted(manifest.routes, key=lambda item: (item.host, item.name)):
        sections.append(
            f"{route.host} {{\n"
            "\ttls internal\n"
            f"\treverse_proxy {route.upstream}\n"
            "}"
        )
    return "\n\n".join(sections) + "\n"


def render_dnsmasq_fragment(manifest: Manifest, address: ipaddress.IPv4Address) -> str:
    """Render exact, deterministic dnsmasq A records."""
    if not any(address in network for network in PRIVATE_IPV4_NETWORKS):
        raise ManifestError("ingress address must be an explicit private IPv4 unicast address")
    return "".join(
        f"host-record={host},{address}\n" for host in sorted(route.host for route in manifest.routes)
    )


def _atomic_write(
    path: Path,
    content: str,
    error_message: str = "cannot write rendered Caddy configuration",
) -> None:
    descriptor = -1
    temporary: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            descriptor = -1
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
        temporary = None
        directory_descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except OSError as error:
        raise ManifestError(error_message) from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    validate_bind = subcommands.add_parser(
        "validate-bind", help="validate the private IPv4 ingress bind address"
    )
    validate_bind.add_argument("--address", required=True)
    validate_bind.add_argument("--allow-test-loopback", action="store_true", help=argparse.SUPPRESS)
    validate = subcommands.add_parser("validate", help="validate a route manifest")
    validate.add_argument("--routes", required=True, type=Path)
    aliases = subcommands.add_parser(
        "check-aliases", help="refuse ambiguous upstream aliases on a Docker network"
    )
    aliases.add_argument("--routes", required=True, type=Path)
    aliases.add_argument("--network", required=True)
    dnsmasq = subcommands.add_parser(
        "render-dnsmasq", help="render exact dnsmasq host records"
    )
    dnsmasq.add_argument("--routes", required=True, type=Path)
    dnsmasq.add_argument("--address", required=True)
    dnsmasq.add_argument("--output", required=True, type=Path)
    render = subcommands.add_parser("render", help="render a validated Caddyfile")
    render.add_argument("--routes", required=True, type=Path)
    render.add_argument("--output", required=True, type=Path)
    return parser


def _fail(message: str) -> NoReturn:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def main(arguments: list[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    try:
        if options.command == "validate-bind":
            validate_ingress_address(
                options.address, allow_test_loopback=options.allow_test_loopback
            )
            return 0
        manifest = load_manifest(options.routes)
        if options.command == "check-aliases":
            check_network_alias_collisions(manifest, options.network)
        if options.command == "render-dnsmasq":
            address = validate_ingress_address(options.address)
            _atomic_write(
                options.output,
                render_dnsmasq_fragment(manifest, address),
                "cannot write rendered dnsmasq configuration",
            )
        if options.command == "render":
            _atomic_write(options.output, render_caddyfile(manifest))
    except ManifestError as error:
        if str(error).startswith("cannot write rendered "):
            _fail(str(error))
        _fail(f"invalid route manifest: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
