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


def redact(value: Any, path: tuple = ()) -> Any:
    """Return a copy of *value* with every secret replaced by ``MASK``."""
    if isinstance(value, dict):
        return {k: redact(v, path + (k,)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, path + (i,)) for i, v in enumerate(value)]
    if is_secret(path) and should_mask(value):
        return MASK
    return value
