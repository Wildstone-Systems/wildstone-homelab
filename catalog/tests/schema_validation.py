"""Small dependency-free executor for the JSON Schema subset in v1 contracts."""

import json
import re
import unicodedata


class ValidationError(ValueError):
    pass


def _json_equal(left, right):
    if type(left) is not type(right):
        return False
    return left == right


def _matches_type(instance, expected):
    checks = {
        "null": lambda value: value is None,
        "object": lambda value: isinstance(value, dict),
        "array": lambda value: isinstance(value, list),
        "string": lambda value: isinstance(value, str),
        "boolean": lambda value: type(value) is bool,
        "integer": lambda value: isinstance(value, int) and type(value) is not bool,
    }
    try:
        return checks[expected](instance)
    except KeyError as exc:
        raise ValidationError(f"unsupported schema type: {expected}") from exc


def validate(instance, schema, path="$"):
    """Raise ValidationError when instance violates the supported schema subset."""

    if "oneOf" in schema:
        matches = 0
        for option in schema["oneOf"]:
            try:
                validate(instance, option, path)
            except ValidationError:
                continue
            matches += 1
        if matches != 1:
            raise ValidationError(f"{path}: expected exactly one matching schema, got {matches}")

    if "type" in schema and not _matches_type(instance, schema["type"]):
        raise ValidationError(f"{path}: expected {schema['type']}")
    if "const" in schema and not _json_equal(instance, schema["const"]):
        raise ValidationError(f"{path}: expected constant {schema['const']!r}")
    if "enum" in schema and not any(_json_equal(instance, item) for item in schema["enum"]):
        raise ValidationError(f"{path}: value is not in enum")

    if isinstance(instance, dict):
        required = schema.get("required", [])
        missing = [key for key in required if key not in instance]
        if missing:
            raise ValidationError(f"{path}: missing required keys {missing}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            unexpected = set(instance) - set(properties)
            if unexpected:
                raise ValidationError(f"{path}: unexpected keys {sorted(unexpected)}")
        for key, value in instance.items():
            if key in properties:
                validate(value, properties[key], f"{path}.{key}")

    if isinstance(instance, list):
        if len(instance) < schema.get("minItems", 0):
            raise ValidationError(f"{path}: array is too short")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            raise ValidationError(f"{path}: array is too long")
        if schema.get("uniqueItems"):
            canonical = [json.dumps(item, sort_keys=True, separators=(",", ":")) for item in instance]
            if len(canonical) != len(set(canonical)):
                raise ValidationError(f"{path}: items must be unique")
        if "items" in schema:
            for index, value in enumerate(instance):
                validate(value, schema["items"], f"{path}[{index}]")

    if isinstance(instance, str):
        normalization = schema.get("x-normalization")
        if normalization is not None:
            if normalization != "NFC":
                raise ValidationError(f"{path}: unsupported normalization")
            if unicodedata.normalize(normalization, instance) != instance:
                raise ValidationError(f"{path}: string is not {normalization}-normalized")
        if len(instance) < schema.get("minLength", 0):
            raise ValidationError(f"{path}: string is too short")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            raise ValidationError(f"{path}: string is too long")
        if "pattern" in schema and re.search(schema["pattern"], instance) is None:
            raise ValidationError(f"{path}: string does not match pattern")

    if isinstance(instance, int) and type(instance) is not bool:
        if "minimum" in schema and instance < schema["minimum"]:
            raise ValidationError(f"{path}: number is below minimum")
        if "maximum" in schema and instance > schema["maximum"]:
            raise ValidationError(f"{path}: number is above maximum")
