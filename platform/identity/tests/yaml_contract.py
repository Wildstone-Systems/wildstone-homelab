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

    parseable = source
    for expression in TRACKED_SECRET_EXPRESSIONS:
        parseable = parseable.replace(expression, '"projected-secret"', 1)
    return yaml.load(parseable, Loader=_UniqueKeyLoader)
