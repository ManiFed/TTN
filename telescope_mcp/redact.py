"""
Mask secrets in parsed config before it leaves the node.

No third-party imports: both the MCP tools and the node agent use this.
"""

from __future__ import annotations

import re
from typing import Any

MASK = "***set***"

_SECRET_KEY = re.compile(r"password|secret|token|api_?key", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"\$\{\w+\}")


def is_secret(path: tuple) -> bool:
    """True when the value at *path* (a tuple of keys) is a credential."""
    if any(_SECRET_KEY.search(str(k)) for k in path):
        return True
    return path[-2:] == ("aavso", "username")


def should_mask(value: Any) -> bool:
    """Empty values and ``${ENV}`` placeholders reveal nothing, so show them."""
    if value is None or value == "":
        return False
    return not (isinstance(value, str) and _PLACEHOLDER.fullmatch(value))


def _secret_values(value: Any, path: tuple = ()):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _secret_values(v, path + (k,))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _secret_values(v, path + (i,))
    elif is_secret(path) and should_mask(value) and not isinstance(value, bool):
        yield type(value), value


def redact(value: Any) -> Any:
    """Return a copy of *value* with every secret replaced by ``MASK``.

    A copy of a secret under an innocent key (a YAML alias or merge source)
    is masked too.
    """
    secrets = set(_secret_values(value))

    def walk(v: Any, path: tuple) -> Any:
        if isinstance(v, dict):
            return {k: walk(x, path + (k,)) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x, path + (i,)) for i, x in enumerate(v)]
        if (type(v), v) in secrets:
            return MASK
        if is_secret(path) and should_mask(v):
            return MASK
        return v

    return walk(value, ())
