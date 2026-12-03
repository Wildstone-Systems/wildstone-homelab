from __future__ import annotations

from collections import Counter
import re

import yaml


JWKS_SECRET_EXPRESSION = (
    '{{ secret "/run/wildstone/secrets/current/identity/authelia-oidc-jwks.pem" '
    '| mindent 10 "|" | msquote }}'
)
HOMARR_DIGEST_EXPRESSION = (
    '{{ secret "/run/wildstone/secrets/current/identity/'
    'homarr-oidc-client-secret-digest" }}'
)
TRACKED_SECRET_EXPRESSIONS = (
    JWKS_SECRET_EXPRESSION,
    HOMARR_DIGEST_EXPRESSION,
)
JWKS_SENTINEL = "__WILDSTONE_AUTHELIA_JWKS_TEMPLATE__"
HOMARR_DIGEST_SENTINEL = "__WILDSTONE_HOMARR_DIGEST_TEMPLATE__"


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False
) -> dict:
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"duplicate YAML mapping key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def load_strict_authelia_yaml(source: str) -> dict:
    expressions = re.findall(r"\{\{[^\n]*?\}\}", source)
    expected = Counter(TRACKED_SECRET_EXPRESSIONS)
    actual = Counter(expressions)
    if actual != expected:
        missing = list((expected - actual).elements())
        extra = list((actual - expected).elements())
        raise ValueError(
            f"template expression allowlist drift: missing={missing!r}, extra={extra!r}"
        )

    parseable = source.replace(JWKS_SECRET_EXPRESSION, f'"{JWKS_SENTINEL}"', 1)
    parseable = parseable.replace(
        HOMARR_DIGEST_EXPRESSION,
        f'"{HOMARR_DIGEST_SENTINEL}"',
        1,
    )
    document = yaml.load(parseable, Loader=_UniqueKeyLoader)

    def count_value(value: object, expected_value: str) -> int:
        if value == expected_value:
            return 1
        if isinstance(value, dict):
            return sum(
                count_value(key, expected_value) + count_value(item, expected_value)
                for key, item in value.items()
            )
        if isinstance(value, list):
            return sum(count_value(item, expected_value) for item in value)
        return 0

    try:
        jwks_key = document["identity_providers"]["oidc"]["jwks"][0]["key"]
        clients = document["identity_providers"]["oidc"]["clients"]
        homarr_clients = [client for client in clients if client.get("client_id") == "homarr"]
        homarr_digest = homarr_clients[0]["client_secret"]
    except (KeyError, IndexError, TypeError, AttributeError) as error:
        raise ValueError("template expression location drift") from error

    if (
        jwks_key != JWKS_SENTINEL
        or len(homarr_clients) != 1
        or homarr_digest != HOMARR_DIGEST_SENTINEL
        or count_value(document, JWKS_SENTINEL) != 1
        or count_value(document, HOMARR_DIGEST_SENTINEL) != 1
    ):
        raise ValueError("template expression location drift")
    return document
