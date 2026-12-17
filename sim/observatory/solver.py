"""
A plate solver double with ASTAP's command line.

The NodeAgent plate-solves by running ``astap -f FILE -ra H -spd D -r R
-update [-fov F] [-d DB]`` and reading the WCS that ASTAP writes into the
FITS header. This module answers the same command against the simulated sky,
so centering and photometry run for real on simulated frames, without
installing ASTAP or its star databases.

It is an honest solver, not a lookup of the simulator's truth: it detects
stars in the pixels and matches them against the sky model's catalogue
around the hint. So it fails where ASTAP fails: a hint farther off than the
search radius gives "No solution found!", a blank or overcast frame gives
"Only N stars". The search is capped at ``MAX_RADIUS_DEG`` from the hint.

Point ``photometry.astap_path`` at a wrapper that runs::

    python -m sim.observatory.solver --seed 1 [--control URL] "$@"

``python -m sim rig`` writes that wrapper for you. With ``--control``, the
solver also honours the ``solver_no_solution`` and ``solver_timeout``
faults of that observatory.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.request
from typing import Optional

import numpy as np

from . import fits_lite
from .render import PROFILES, deproject, project
from .sky import SkyModel, angular_sep_deg

MAX_RADIUS_DEG = 10.0
MIN_MATCHES = 6
N_IMAGE = 24
N_CATALOG = 40


# ── Star detection ────────────────────────────────────────────────────────────

def _box3(a: np.ndarray) -> np.ndarray:
    p = np.pad(a, 1, mode="edge")
    s = np.zeros_like(a)
    for dy in range(3):
        for dx in range(3):
            s += p[dy:dy + a.shape[0], dx:dx + a.shape[1]]
    return s


def detect_stars(img: np.ndarray, nsigma: float = 5.0, max_stars: int = 200) -> np.ndarray:
    """Rows of (col, row, flux), brightest first. Rejects single hot pixels."""
    img = np.asarray(img, dtype=np.float64)
    med = float(np.median(img))
    mad = float(np.median(np.abs(img - med))) * 1.4826
    if not mad > 0:
        mad = float(np.std(img)) or 1.0
    sm = _box3(img - med)
    thresh = nsigma * mad * 3.0          # a 3x3 sum of noise has 3x the sigma
    p = np.pad(sm, 1, mode="constant", constant_values=-np.inf)
    h, w = sm.shape
    peak = sm > thresh
    for dy in range(3):
        for dx in range(3):
            if dy == 1 and dx == 1:
                continue
            peak &= sm >= p[dy:dy + h, dx:dx + w]
    ys, xs = np.nonzero(peak)
    keep = (ys >= 3) & (ys < h - 3) & (xs >= 3) & (xs < w - 3)
    ys, xs = ys[keep], xs[keep]
    out = []
    for y, x in zip(ys, xs):
        stamp = img[y - 2:y + 3, x - 2:x + 3] - med
        flux = float(stamp.sum())
        if flux <= 0:
            continue
        center = float(img[y - 1:y + 2, x - 1:x + 2].max() - med)
        if center / max(float(sm[y, x]), 1e-9) > 0.7:    # a hot pixel, not a star
            continue
        wts = np.clip(stamp, 0, None)
        tot = float(wts.sum()) or 1.0
        gy, gx = np.mgrid[-2:3, -2:3]
        out.append((x + float((wts * gx).sum()) / tot,
                    y + float((wts * gy).sum()) / tot, flux))
    if not out:
        return np.zeros((0, 3))
    arr = np.array(out)
    arr = arr[np.argsort(-arr[:, 2])]
    # Merge duplicates closer than 3 px (a trailed or blended star).
    kept = []
    for s in arr:
        if all((s[0] - k[0]) ** 2 + (s[1] - k[1]) ** 2 > 9 for k in kept):
            kept.append(s)
        if len(kept) >= max_stars:
            break
    return np.array(kept)


# ── Matching ──────────────────────────────────────────────────────────────────

def _pairs(pts: np.ndarray):
    i, j = np.triu_indices(len(pts), 1)
    d = pts[j] - pts[i]
    return np.hypot(d[:, 0], d[:, 1]), np.arctan2(d[:, 1], d[:, 0])


def _fit_rotation(img_uv: np.ndarray, cat_xy: np.ndarray) -> tuple:
    """Least-squares (theta, tx, ty) with cat = M(theta) @ img + t,
    M = [[cos, sin], [-sin, cos]]."""
    mu_i, mu_c = img_uv.mean(axis=0), cat_xy.mean(axis=0)
    a, b = img_uv - mu_i, cat_xy - mu_c
    # Maximise sum of b . M a over theta.
    s_cos = float((a[:, 0] * b[:, 0] + a[:, 1] * b[:, 1]).sum())
    s_sin = float((a[:, 1] * b[:, 0] - a[:, 0] * b[:, 1]).sum())
    th = math.atan2(s_sin, s_cos)
    c, s = math.cos(th), math.sin(th)
    rot = np.array([[c, s], [-s, c]])
    t = mu_c - rot @ mu_i
    return th, t


def _match_field(img_uv: np.ndarray, img_pairs: tuple, cat_xy: np.ndarray,
                 sorted_cat_pairs: tuple, tol_deg: float):
    """Find rotation + translation mapping image to catalogue (both in deg).
    Returns (theta, t, matched_index_pairs) or None."""
    il, ia = img_pairs
    cl_s, ca_s = sorted_cat_pairs
    lo = np.searchsorted(cl_s, il - tol_deg)
    hi = np.searchsorted(cl_s, il + tol_deg)
    sizes = hi - lo
    ends = sizes.cumsum()
    if not ends.size or not ends[-1]:
        return None
    # Gather the matching length ranges without a Python loop per image pair.
    indices = np.repeat(hi - ends, sizes) + np.arange(ends[-1])
    thetas = np.repeat(ia, sizes) - ca_s[indices]
    th_all = np.concatenate((thetas, thetas + math.pi)) % (2 * math.pi)
    bins = 180
    hist, edges = np.histogram(th_all, bins=bins, range=(0, 2 * math.pi))
    hist = hist + np.roll(hist, 1)                 # tolerate bin edges
    best = None
    for b in np.argsort(-hist)[:3]:
        if hist[b] < 3:
            break
        # The bin edge is only good to a bin width (2 degrees), and 2 degrees
        # moves a star at the frame's edge by tens of pixels, far more than
        # the translation vote below tolerates. Take the median of the pair
        # angles that voted for this peak instead: true pairs agree to a
        # fraction of a degree, chance pairs are spread evenly across it.
        th = float(edges[b])
        near = (th_all - th + math.pi) % (2 * math.pi) - math.pi
        near = near[np.abs(near) <= 2 * math.pi / bins]
        if len(near):
            th = (th + float(np.median(near))) % (2 * math.pi)
        c, s = math.cos(th), math.sin(th)
        rot_img = img_uv @ np.array([[c, -s], [s, c]])   # rows: M @ p
        diff = cat_xy[None, :, :] - rot_img[:, None, :]
        flat = diff.reshape(-1, 2)
        cell = 2.0 * tol_deg
        keys = np.round(flat / cell).astype(np.int64)
        # Pack the two cell coordinates in lexicographic order. Sorting 1-D
        # integers avoids a structured-array sort at every trial centre.
        y = keys[:, 1] - keys[:, 1].min()
        packed = (keys[:, 0] - keys[:, 0].min()) * (y.max() + 1) + y
        cells, counts = np.unique(packed, return_counts=True)
        top = int(np.argmax(counts))
        if counts[top] < 4:
            continue
        t = flat[packed == cells[top]].mean(axis=0)
        for _ in range(3):
            c, s = math.cos(th), math.sin(th)
            pred = img_uv @ np.array([[c, -s], [s, c]]) + t
            dd = np.hypot(*(pred[:, None, :] - cat_xy[None, :, :]).transpose(2, 0, 1))
            j = np.argmin(dd, axis=1)
            ok = dd[np.arange(len(pred)), j] < 2.5 * tol_deg
            if ok.sum() < 3:
                break
            th, t = _fit_rotation(img_uv[ok], cat_xy[j[ok]])
        n = int(ok.sum()) if ok.sum() >= 3 else 0
        if best is None or n > best[2]:
            best = (th, t, n, list(zip(np.nonzero(ok)[0], j[ok])))
    if best is None or best[2] < MIN_MATCHES:
        return None
    return best[0], best[1], best[3]


def solve(img: np.ndarray, hint_ra: float, hint_dec: float, radius_deg: float,
          scale_deg: float, sky: SkyModel, bayer: bool = False,
          deadline: Optional[float] = None) -> dict:
    """Solve ``img``. Returns {"ok": True, wcs...} or {"ok": False, "message": ...}."""
    if bayer:
        h2, w2 = img.shape[0] // 2 * 2, img.shape[1] // 2 * 2
        lum = img[:h2, :w2].reshape(h2 // 2, 2, w2 // 2, 2).mean(axis=(1, 3))
        stars = detect_stars(lum)
        if len(stars):
            stars[:, 0] = stars[:, 0] * 2 + 0.5
            stars[:, 1] = stars[:, 1] * 2 + 0.5
    else:
        stars = detect_stars(img)
    n_found = len(stars)
    if n_found < MIN_MATCHES:
        return {"ok": False, "message": f"Only {n_found} stars found in the image. "
                                        "No solution found!"}
    rows, cols = img.shape
    cx, cy = (cols - 1) / 2.0, (rows - 1) / 2.0
    top = stars[:N_IMAGE]
    img_uv = np.column_stack([-(top[:, 0] - cx) * scale_deg, (top[:, 1] - cy) * scale_deg])
    half_diag = 0.5 * math.hypot(rows, cols) * scale_deg
    fov_area = rows * cols * scale_deg ** 2
    # Pick a catalogue depth that gives about N_CATALOG stars per field.
    mag_cut = sky.mag_limit
    for m in np.arange(8.0, sky.mag_limit + 0.01, 0.25):
        if sky.expected_count(m, fov_area) >= N_CATALOG:
            mag_cut = float(m)
            break
    # The catalogue is cut to a circle round each trial centre, which holds
    # more sky than the frame; keep enough stars that about N_CATALOG of
    # them land inside the frame whatever its roll.
    n_cat = int(N_CATALOG * math.pi * (half_diag * 1.15) ** 2 / fov_area)
    radius = min(float(radius_deg), MAX_RADIUS_DEG)
    cat = sky.stars_in_cone(hint_ra, hint_dec, radius + half_diag, mag_limit=mag_cut)
    cra, cdec = np.asarray(cat["ra"]), np.asarray(cat["dec"])
    step = 0.45 * min(rows, cols) * scale_deg
    tol = 2.0 * scale_deg
    centers = [(hint_ra, hint_dec)]
    n_ring = int(math.ceil(radius / step))
    for k in range(1, n_ring + 1):
        r = k * step
        n_around = max(6, int(math.ceil(2 * math.pi * r / step)))
        for q in range(n_around):
            a = 2 * math.pi * q / n_around
            ra, dec = deproject(r * math.sin(a), r * math.cos(a), hint_ra, hint_dec)
            centers.append((float(ra), float(dec)))
    # A frame can reach the solver mirrored: NodeAgent's centring path
    # transposes the Alpaca image array before writing the FITS it solves.
    # Real ASTAP handles either parity, so try the image as is and flipped.
    uv_by_parity = {1: img_uv, -1: img_uv * np.array([-1.0, 1.0])}
    img_pairs = {}
    for parity, uv in uv_by_parity.items():
        lengths, angles = _pairs(uv)
        use = lengths > 15 * tol
        img_pairs[parity] = lengths[use], angles[use]
    best = None
    for ra_g, dec_g in centers:
        if deadline is not None and time.monotonic() > deadline:
            break
        sep = angular_sep_deg(cra, cdec, ra_g, dec_g)
        sel = np.nonzero(sep < half_diag * 1.15)[0][:n_cat]
        if len(sel) < MIN_MATCHES:
            continue
        xi, eta, _ = project(cra[sel], cdec[sel], ra_g, dec_g)
        cat_xy = np.column_stack([xi, eta])
        lengths, angles = _pairs(cat_xy)
        order = np.argsort(lengths)
        sorted_cat_pairs = lengths[order], angles[order]
        for parity, uv in uv_by_parity.items():
            res = _match_field(uv, img_pairs[parity], cat_xy, sorted_cat_pairs, tol)
            if res is None:
                continue
            th, t, pairs = res
            if best is None or len(pairs) > len(best[3]):
                best = (ra_g, dec_g, (th, t), pairs, sel, parity)
        if best is not None and len(best[3]) >= 12:
            break
    if best is None:
        return {"ok": False, "message": "No solution found!", "stars": n_found}
    ra_g, dec_g, (th, t), pairs, sel, parity = best
    img_uv = uv_by_parity[parity]
    ra0, dec0 = deproject(float(t[0]), float(t[1]), ra_g, dec_g)
    ra0, dec0 = float(ra0), float(dec0)
    # Refit about the solved centre so CRVAL is the tangent point.
    ii = np.array([p[0] for p in pairs])
    jj = np.array([p[1] for p in pairs])
    xi, eta, _ = project(cra[sel][jj], cdec[sel][jj], ra0, dec0)
    th, t = _fit_rotation(img_uv[ii], np.column_stack([xi, eta]))
    ra0, dec0 = deproject(float(t[0]), float(t[1]), ra0, dec0)
    ra0, dec0 = float(ra0) % 360.0, float(dec0)
    # ASTAP's -r is a search radius: a field whose centre lies beyond it
    # (plus half a field, since the hint only has to fall inside the frame)
    # is not a solution, however well its stars match.
    limit = float(radius_deg) + 0.5 * min(rows, cols) * scale_deg
    if float(angular_sep_deg(np.array([ra0]), np.array([dec0]), hint_ra, hint_dec)[0]) > limit:
        return {"ok": False, "message": "No solution found!", "stars": n_found}
    roll = math.degrees(th)
    return {"ok": True, "ra_deg": ra0, "dec_deg": dec0,
            "roll_deg": roll, "parity": parity, "scale_deg": scale_deg,
            "matches": len(pairs), "stars": n_found, "width": cols, "height": rows}


def wcs_cards(sol: dict) -> dict:
    th = math.radians(sol["roll_deg"])
    s = sol["scale_deg"]
    p = sol.get("parity", 1)          # -1: the frame is mirrored
    w, h = sol["width"], sol["height"]
    return {
        "CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN",
        "CUNIT1": "deg", "CUNIT2": "deg",
        "EQUINOX": 2000.0,
        "CRVAL1": sol["ra_deg"], "CRVAL2": sol["dec_deg"],
        "CRPIX1": (w - 1) / 2.0 + 1.0, "CRPIX2": (h - 1) / 2.0 + 1.0,
        "CD1_1": -p * s * math.cos(th), "CD1_2": s * math.sin(th),
        "CD2_1": p * s * math.sin(th), "CD2_2": s * math.cos(th),
        "CROTA1": sol["roll_deg"], "CROTA2": sol["roll_deg"],
        "PLTSOLVD": True,
    }


# ── Command line (ASTAP-compatible subset) ────────────────────────────────────

def _scale_candidates(h: dict, rows: int, fov: Optional[float]) -> list:
    if fov:
        return [fov / rows]
    if h.get("FOCALLEN") and (h.get("XPIXSZ") or h.get("PIXSIZE1")):
        px = float(h.get("XPIXSZ") or h.get("PIXSIZE1")) * float(h.get("XBINNING", 1))
        return [206.265 * px / float(h["FOCALLEN"]) / 3600.0]
    return sorted({p.scale_deg * (2 if rows < p.height // 1.5 else 1) for p in PROFILES.values()})


def _faults(control: Optional[str]) -> dict:
    if not control:
        return {}
    try:
        with urllib.request.urlopen(control.rstrip("/") + "/sim/v1/faults", timeout=5) as r:
            return json.load(r).get("active", {})
    except Exception:
        return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="astap (Telescope Net sim)", add_help=True)
    ap.add_argument("-f", dest="file", required=True)
    ap.add_argument("-ra", dest="ra_hours", type=float)
    ap.add_argument("-spd", dest="spd", type=float)
    ap.add_argument("-r", dest="radius", type=float, default=30.0)
    ap.add_argument("-fov", dest="fov", type=float, default=None)
    ap.add_argument("-d", dest="db", default=None)
    ap.add_argument("-z", dest="downsample", default=None)
    ap.add_argument("-update", action="store_true")
    ap.add_argument("-wcs", action="store_true")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--mag-limit", type=float, default=16.0)
    ap.add_argument("--control", default=None)
    ap.add_argument("--time-limit", type=float, default=60.0)
    args, _unknown = ap.parse_known_args(argv)

    faults = _faults(args.control)
    if "solver_timeout" in faults:
        time.sleep(float(faults["solver_timeout"].get("seconds", 95)))
        print("Error: solve timed out", file=sys.stderr)
        return 1
    if "solver_no_solution" in faults:
        print("No solution found!")
        return 1

    try:
        img, h = fits_lite.read_image(args.file)
    except Exception as exc:
        print(f"Error reading {args.file}: {exc}", file=sys.stderr)
        return 1
    if args.ra_hours is not None and args.spd is not None:
        ra, dec, radius = args.ra_hours * 15.0, args.spd - 90.0, args.radius
    else:
        ra = float(h.get("CRVAL1", h.get("RA", 0.0)))
        dec = float(h.get("CRVAL2", h.get("DEC", 0.0)))
        radius = args.radius
    fov = args.fov if args.fov and args.fov > 0 else None
    bayer = bool(str(h.get("BAYERPAT", "")).strip())
    sky = SkyModel(seed=args.seed, mag_limit=args.mag_limit)
    deadline = time.monotonic() + args.time_limit
    sol = None
    for scale in _scale_candidates(h, img.shape[0], fov):
        sol = solve(img, ra, dec, radius, scale, sky, bayer=bayer, deadline=deadline)
        if sol["ok"]:
            break
    if not sol or not sol["ok"]:
        print((sol or {}).get("message", "No solution found!"))
        return 1
    cards = wcs_cards(sol)
    if args.update:
        fits_lite.update_header(args.file, cards)
    base = args.file.rsplit(".", 1)[0]
    with open(base + ".ini", "w") as fh:
        fh.write("PLTSOLVD=T\n")
        fh.write(f"CRVAL1={sol['ra_deg']:.7f}\nCRVAL2={sol['dec_deg']:.7f}\n")
        fh.write(f"CROTA2={sol['roll_deg']:.4f}\n")
    print(f"Solution found: {sol['ra_deg'] / 15:.5f}h {sol['dec_deg']:+.4f}° "
          f"({sol['matches']} of {sol['stars']} stars matched)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
