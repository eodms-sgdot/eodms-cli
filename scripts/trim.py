"""Local CQL2-style comparisons for STAC result attributes."""

import re
from datetime import datetime, timezone


_TOKEN = re.compile(
    r"\s*(?:"
    r"(?P<string>'(?:''|[^'])*')|"
    r"(?P<date>\d{4}-\d{2}-\d{2}(?:[Tt]\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})?)?)|"
    r"(?P<number>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)|"
    r"(?P<operator><=|>=|<>|=|<|>)|"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_:.-]*)|"
    r"(?P<paren>[()]))"
)
_MISSING = object()


def _date(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Invalid date or timestamp: {value!r}") from exc
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def parse_trim(expression):
    tokens = []
    position = 0
    while position < len(expression):
        if not expression[position:].strip():
            break
        match = _TOKEN.match(expression, position)
        if not match:
            raise ValueError(f"Invalid trim expression near {expression[position:]!r}")
        tokens.append((match.lastgroup, match.group(match.lastgroup)))
        position = match.end()

    index = 0

    def peek(value=None):
        if index >= len(tokens):
            return False
        return value is None or tokens[index][1].upper() == value

    def take(kind=None, value=None):
        nonlocal index
        if not peek(value) or (kind is not None and tokens[index][0] != kind):
            expected = value or kind or "token"
            raise ValueError(f"Expected {expected} in trim expression.")
        token = tokens[index]
        index += 1
        return token[1]

    def comparison():
        if peek("("):
            take(value="(")
            node = disjunction()
            take(value=")")
            return node
        field = take(kind="name")
        operator = take(kind="operator")
        if peek("DATE") or peek("TIMESTAMP"):
            take(kind="name")
            take(value="(")
            value = take(kind="string")[1:-1].replace("''", "'")
            take(value=")")
            literal = ("date", _date(value))
        else:
            if not peek():
                raise ValueError("Expected a value in trim expression.")
            kind, value = tokens[index]
            take()
            if kind == "string":
                value = value[1:-1].replace("''", "'")
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[Tt].*)?", value):
                    literal = ("date", _date(value))
                else:
                    literal = ("string", value)
            elif kind == "date":
                literal = ("date", _date(value))
            elif kind == "number":
                literal = ("number", float(value) if any(c in value for c in ".eE") else int(value))
            elif kind == "name" and value.upper() in ("TRUE", "FALSE"):
                literal = ("boolean", value.upper() == "TRUE")
            else:
                raise ValueError("Expected a quoted string, number, boolean, or ISO date.")
        return ("compare", field, operator, literal)

    def conjunction():
        node = comparison()
        while peek("AND"):
            take(value="AND")
            node = ("and", node, comparison())
        return node

    def disjunction():
        node = conjunction()
        while peek("OR"):
            take(value="OR")
            node = ("or", node, conjunction())
        return node

    result = disjunction()
    if index != len(tokens):
        raise ValueError(f"Unexpected token {tokens[index][1]!r} in trim expression.")
    return result


def matches_trim(feature, expression):
    operation = expression[0]
    if operation == "and":
        return matches_trim(feature, expression[1]) and matches_trim(feature, expression[2])
    if operation == "or":
        return matches_trim(feature, expression[1]) or matches_trim(feature, expression[2])

    _, field, operator, (kind, expected) = expression
    properties = feature.get("properties") or {}
    if not isinstance(properties, dict):
        raise ValueError("Feature properties must be an object or null.")
    actual = properties.get(field, feature.get(field, _MISSING))
    if actual is _MISSING or actual is None:
        return False
    if kind == "date":
        if not isinstance(actual, str):
            raise ValueError(f"Attribute {field!r} must contain an ISO date.")
        actual = _date(actual)
    elif kind == "number":
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            raise ValueError(f"Attribute {field!r} must be a number.")
    elif kind == "boolean":
        if not isinstance(actual, bool):
            raise ValueError(f"Attribute {field!r} must be a boolean.")
    elif not isinstance(actual, str):
        raise ValueError(f"Attribute {field!r} must be a string.")

    if operator == "=":
        return actual == expected
    if operator == "<>":
        return actual != expected
    if operator == "<":
        return actual < expected
    if operator == "<=":
        return actual <= expected
    if operator == ">":
        return actual > expected
    return actual >= expected
