"""
Just enough FITS to read a 2-D image and rewrite its header, with numpy only.

The solver double has to read the frames the NodeAgent writes (astropy,
BITPIX -32) and write WCS cards back in place, as ASTAP's ``-update`` does.
It runs in tests where astropy may not be installed, so it can't use it.
"""

from __future__ import annotations

import os
import tempfile

import numpy as np

BLOCK = 2880
_DTYPES = {8: ">u1", 16: ">i2", 32: ">i4", 64: ">i8", -32: ">f4", -64: ">f8"}


def _parse_value(raw: str):
    raw = raw.strip()
    if raw.startswith("'"):
        end = raw.find("'", 1)
        while end != -1 and end + 1 < len(raw) and raw[end + 1] == "'":
            end = raw.find("'", end + 2)
        return raw[1:end if end != -1 else None].replace("''", "'").rstrip()
    val = raw.split("/", 1)[0].strip()
    if val == "T":
        return True
    if val == "F":
        return False
    try:
        return int(val)
    except ValueError:
        try:
            return float(val.replace("D", "E"))
        except ValueError:
            return val


def read_header(path: str) -> tuple:
    """(cards, data_offset): cards is a list of (key, value, raw80)."""
    cards = []
    with open(path, "rb") as fh:
        offset = 0
        while True:
            block = fh.read(BLOCK)
            if len(block) < BLOCK:
                raise ValueError(f"{path}: truncated FITS header")
            offset += BLOCK
            for i in range(0, BLOCK, 80):
                raw = block[i:i + 80].decode("ascii", "replace")
                key = raw[:8].strip()
                if key == "END":
                    return cards, offset
                if raw[8:10] == "= ":
                    cards.append((key, _parse_value(raw[10:]), raw))
                else:
                    cards.append((key, None, raw))


def header_dict(cards: list) -> dict:
    return {k: v for k, v, _ in cards if k and v is not None}


def read_image(path: str) -> tuple:
    """(data as float64 (rows, cols), header dict)."""
    cards, offset = read_header(path)
    h = header_dict(cards)
    bitpix = int(h["BITPIX"])
    naxis = int(h.get("NAXIS", 0))
    if naxis < 2:
        raise ValueError(f"{path}: not an image (NAXIS={naxis})")
    shape = [int(h[f"NAXIS{i}"]) for i in range(naxis, 0, -1)]
    count = int(np.prod(shape))
    data = np.fromfile(path, dtype=_DTYPES[bitpix], count=count, offset=offset)
    data = data.reshape(shape).astype(np.float64)
    while data.ndim > 2:
        data = data[0]
    bscale = float(h.get("BSCALE", 1.0))
    bzero = float(h.get("BZERO", 0.0))
    if bscale != 1.0 or bzero != 0.0:
        data = data * bscale + bzero
    return data, h


def format_card(key: str, value, comment: str = "") -> str:
    if isinstance(value, bool):
        v = f"{'T' if value else 'F':>20}"
    elif isinstance(value, (int, np.integer)):
        v = f"{int(value):>20}"
    elif isinstance(value, (float, np.floating)):
        s = f"{float(value):.12G}"
        if "." not in s and "E" not in s:
            s += "."
        v = f"{s:>20}"
    else:
        s = str(value).replace("'", "''")
        v = f"'{s:<8}'"
    card = f"{key:<8}= {v}"
    if comment:
        card += f" / {comment}"
    return card[:80].ljust(80)


def write_image(path: str, data: np.ndarray, header: dict) -> None:
    """Write a float32 image with the given extra header cards."""
    data = np.asarray(data, dtype=">f4")
    cards = [format_card("SIMPLE", True), format_card("BITPIX", -32),
             format_card("NAXIS", 2), format_card("NAXIS1", data.shape[1]),
             format_card("NAXIS2", data.shape[0])]
    for k, v in header.items():
        if k.upper() in ("SIMPLE", "BITPIX", "NAXIS", "NAXIS1", "NAXIS2", "END"):
            continue
        cards.append(format_card(k.upper(), v))
    head = "".join(cards) + "END".ljust(80)
    head += " " * (-len(head) % BLOCK)
    raw = data.tobytes()
    raw += b"\0" * (-len(raw) % BLOCK)
    with open(path, "wb") as fh:
        fh.write(head.encode("ascii"))
        fh.write(raw)


def update_header(path: str, updates: dict, comments: dict | None = None) -> None:
    """Replace or append cards, keeping the data bytes as they are."""
    comments = comments or {}
    cards, offset = read_header(path)
    keys = {k.upper(): v for k, v in updates.items()}
    out, seen = [], set()
    for key, _, raw in cards:
        if key in keys:
            out.append(format_card(key, keys[key], comments.get(key, "")))
            seen.add(key)
        else:
            out.append(raw)
    for key, value in keys.items():
        if key not in seen:
            out.append(format_card(key, value, comments.get(key, "")))
    head = "".join(out) + "END".ljust(80)
    head += " " * (-len(head) % BLOCK)
    with open(path, "rb") as fh:
        fh.seek(offset)
        body = fh.read()
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".fitsupd-", dir=d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(head.encode("ascii"))
            fh.write(body)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
