"""
Keep config.yaml secrets out of read responses, and keep a masked value that
is written back from replacing the stored secret.
"""

from __future__ import annotations

import json
from typing import Any

import yaml

from telescope_mcp.redact import MASK, is_secret, redact, should_mask


def _shares_nodes(text: str) -> bool:
    """True if *text* uses anchors, aliases or merge keys.

    Then one span of text can serve several paths, so it can't be edited in
    place and the parsed data has to be rewritten instead.
    """
    return any(
        isinstance(t, (yaml.AnchorToken, yaml.AliasToken))
        or (isinstance(t, yaml.ScalarToken) and t.plain and t.value == "<<")
        for t in yaml.scan(text, Loader=yaml.SafeLoader))


def _dump(data: Any) -> str:
    return yaml.dump(data, default_flow_style=False, allow_unicode=True,
                     sort_keys=False)


def _scalars(node, path: tuple = ()):
    """Yield ``(path, node)`` for every scalar value in a composed YAML tree."""
    if isinstance(node, yaml.ScalarNode):
        yield path, node
        return
    if isinstance(node, yaml.MappingNode):
        for key, val in node.value:
            yield from _scalars(val, path + (key.value,))
    elif isinstance(node, yaml.SequenceNode):
        for i, val in enumerate(node.value):
            yield from _scalars(val, path + (i,))


def _splice(text: str, edits: dict) -> str:
    """Apply ``{(start, end): replacement}`` edits, preserving everything else."""
    for (start, end), new in sorted(edits.items(), reverse=True):
        if text[start:end].endswith("\n"):     # block scalar (| or >)
            new += "\n"
        text = text[:start] + new + text[end:]
    return text


def redact_text(text: str) -> str:
    """Mask secrets in raw YAML, keeping comments and layout.

    A file with anchors or merge keys is re-written from its parsed form,
    which drops comments.

    Raises ``yaml.YAMLError`` if the file cannot be parsed, since secrets
    cannot then be located.
    """
    if _shares_nodes(text):
        return _dump(redact(yaml.safe_load(text)))
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if root is None:
        return text
    edits = {}
    for path, node in _scalars(root):
        is_null = node.tag == "tag:yaml.org,2002:null"
        if is_secret(path) and not is_null and should_mask(node.value):
            edits[(node.start_mark.index, node.end_mark.index)] = f'"{MASK}"'
    return _splice(text, edits)


def _lookup(data: Any, path: tuple) -> Any:
    for key in path:
        try:
            data = data[key]
        except (KeyError, IndexError, TypeError):
            # YAML keys may not be strings; composed paths always are.
            if not isinstance(data, dict):
                return None
            data = next((v for k, v in data.items() if str(k) == str(key)), None)
    return data


def restore_text(text: str, current: dict) -> str:
    """Put stored secrets back where *text* still holds the mask."""
    if MASK not in text:
        return text
    if _shares_nodes(text):
        return _dump(restore(yaml.safe_load(text), current))
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    edits = {}
    for path, node in _scalars(root):
        if node.value == MASK:
            stored = _lookup(current, path)
            edits[(node.start_mark.index, node.end_mark.index)] = json.dumps(
                "" if stored is None else stored, ensure_ascii=False, default=str)
    return _splice(text, edits)


def restore(new: Any, current: Any) -> Any:
    """Replace each ``MASK`` in *new* with the value stored in *current*.

    A mask with nothing stored behind it is dropped, never saved.
    """
    if isinstance(new, dict):
        old = current if isinstance(current, dict) else {}
        return {k: restore(v, old.get(k)) for k, v in new.items()
                if not (v == MASK and k not in old)}
    if isinstance(new, list):
        old = current if isinstance(current, list) else []
        return [restore(v, old[i] if i < len(old) else None)
                for i, v in enumerate(new)]
    if new == MASK:
        return "" if current is None else current
    return new
