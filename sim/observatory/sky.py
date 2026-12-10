"""
The simulated sky: a deterministic star field covering the whole sphere, plus
variable stars whose brightness the simulator knows exactly.

Nothing here comes from a real catalog. Stars are drawn per 1-degree sky cell
from a seeded generator, so the same seed always gives the same sky, any
pointing can be rendered without a download, and the plate solver double
(``sim.observatory.solver``) can regenerate the same stars to solve against.

Star counts follow a simple cumulative law fitted to typical mid-latitude
fields, log10 N(<V) per square degree = 0.18 + 0.38 * (V - 10):

    V = 10 → ~1.5 /deg²     V = 12 → ~9 /deg²
    V = 14 → ~50 /deg²      V = 15 → ~120 /deg²

which is close enough to give a Seestar frame (0.7° x 1.3°) the right number
of solvable stars and comparison stars without pretending to be the Milky Way.

Variables
---------
Any slew target can get a "planted" variable star exactly at the commanded
coordinates (see ``SkyModel.plant``). Its light curve is a sine wave whose
mean, amplitude and period are seeded from its position, so the truth is
reproducible and known: ``SkyModel.magnitude(var, jd)``. Photometry run
against a simulated frame can be checked against that number.

The comparison catalog written for the node's ``file`` backend
(``photometry.comparison_star_file``) holds the exact magnitudes the frames
were rendered with, so a correct photometry pipeline recovers the planted
variable's magnitude to within its noise.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
from dataclasses import asdict, dataclass
from typing import Optional

import numpy as np

#: log10 of the cumulative star count per deg² brighter than V = 10.
LOG_N_AT_10 = 0.18
#: d log10 N / dV.
COUNT_SLOPE = 0.38

#: Every sky cell is generated to this depth, whatever ``mag_limit`` a model
#: shows, so two models with the same seed agree star for star.
GEN_LIMIT = 16.5

#: Planted variables closer than this to an existing one are the same star.
PLANT_MATCH_DEG = 0.5


def cumulative_density(mag: float) -> float:
    """Stars per square degree brighter than ``mag``."""
    return 10.0 ** (LOG_N_AT_10 + COUNT_SLOPE * (mag - 10.0))


def angular_sep_deg(ra1, dec1, ra2, dec2):
    """Great-circle separation in degrees (vectorised over numpy arrays)."""
    ra1, dec1, ra2, dec2 = (np.radians(np.asarray(v, dtype=float))
                            for v in (ra1, dec1, ra2, dec2))
    s = (np.sin((dec2 - dec1) / 2.0) ** 2
         + np.cos(dec1) * np.cos(dec2) * np.sin((ra2 - ra1) / 2.0) ** 2)
    return np.degrees(2.0 * np.arcsin(np.sqrt(np.clip(s, 0.0, 1.0))))


def jd_from_unix(t: float) -> float:
    return t / 86400.0 + 2440587.5


@dataclass
class Variable:
    """A variable star with a known sine-wave light curve."""

    name: str
    ra_deg: float
    dec_deg: float
    mean_mag: float
    amplitude: float          # peak-to-peak, magnitudes
    period_d: float
    phase0: float = 0.0       # cycles
    planted: bool = False

    def magnitude(self, jd: float) -> float:
        phase = jd / self.period_d + self.phase0
        return self.mean_mag + 0.5 * self.amplitude * math.sin(2.0 * math.pi * phase)

    def to_dict(self) -> dict:
        return asdict(self)


def _seed_from_coords(ra_deg: float, dec_deg: float, seed: int) -> int:
    key = f"{seed}:{round(ra_deg, 3)}:{round(dec_deg, 3)}".encode()
    return int.from_bytes(hashlib.sha256(key).digest()[:8], "little")


def _sim_name(ra_deg: float, dec_deg: float) -> str:
    """An IAU-style name, so nothing could mistake it for a real star."""
    ra_h = (ra_deg % 360.0) / 15.0
    h = int(ra_h)
    m = (ra_h - h) * 60.0
    sign = "+" if dec_deg >= 0 else "-"
    d = abs(dec_deg)
    dd = int(d)
    dm = (d - dd) * 60.0
    return f"SIM J{h:02d}{m:04.1f}{sign}{dd:02d}{dm:04.1f}"


def _ids(codes) -> np.ndarray:
    """Catalogue ids like SIM-134-013-0293 (dec band, RA cell, index)."""
    return np.array([f"SIM-{c // 10_000_000:03d}-{(c // 10000) % 1000:03d}-{c % 10000:04d}"
                     for c in np.asarray(codes, dtype=np.int64).tolist()], dtype=object)


class SkyModel:
    """Deterministic all-sky star field plus variable stars.

    ``seed``       picks the sky; two simulators with the same seed see the
                   same stars (and the solver double reads the same seed).
    ``mag_limit``  faintest star returned (at most ``GEN_LIMIT``).
    ``mag_bright`` brightest star generated (keeps frames from saturating
                   wholesale; real bright stars are rare per field anyway).
    ``density``    multiplies the star count law (0.3 for a sparse
                   high-latitude field, 3 for the Milky Way).
    """

    def __init__(self, seed: int = 1, mag_limit: float = 15.5,
                 mag_bright: float = 4.0, density: float = 1.0):
        self.seed = int(seed)
        self.mag_limit = min(float(mag_limit), GEN_LIMIT)
        self.mag_bright = float(mag_bright)
        self.density = float(density)
        self._lock = threading.Lock()
        self.variables: list[Variable] = []
        # Cache per instance; lru_cache on a bound method would pin self.
        self._cell_cache: dict = {}

    # ── Static stars ──────────────────────────────────────────────────────

    def describe(self) -> dict:
        return {"seed": self.seed, "mag_limit": self.mag_limit,
                "mag_bright": self.mag_bright, "density": self.density}

    @staticmethod
    def _n_ra_cells(band: int) -> int:
        centre = math.radians(band + 0.5)
        return max(1, int(round(360.0 * math.cos(centre))))

    def expected_count(self, mag: float, area_deg2: float) -> float:
        """Mean number of static stars brighter than ``mag`` in ``area_deg2``."""
        return area_deg2 * cumulative_density(min(mag, GEN_LIMIT)) * self.density

    def _cell(self, band: int, ra_idx: int):
        """(ra, dec, mag, codes) arrays for one sky cell. Cached."""
        key = (band, ra_idx)
        hit = self._cell_cache.get(key)
        if hit is not None:
            return hit
        n_ra = self._n_ra_cells(band)
        width = 360.0 / n_ra
        lo, hi = math.radians(band), math.radians(band + 1)
        area = width * (math.sin(hi) - math.sin(lo)) * (180.0 / math.pi)
        rng = np.random.default_rng([self.seed & 0xFFFFFFFF, band + 90, ra_idx])
        expected = area * cumulative_density(GEN_LIMIT) * self.density
        n = int(rng.poisson(expected))
        ra = (ra_idx + rng.random(n)) * width
        sin_dec = math.sin(lo) + rng.random(n) * (math.sin(hi) - math.sin(lo))
        dec = np.degrees(np.arcsin(np.clip(sin_dec, -1.0, 1.0)))
        u = rng.random(n)
        mag = GEN_LIMIT + np.log10(np.maximum(u, 1e-12)) / COUNT_SLOPE
        codes = ((band + 90) * 1000 + ra_idx) * 10000 + np.arange(n, dtype=np.int64)
        keep = mag >= self.mag_bright
        out = (ra[keep], dec[keep], np.round(mag[keep], 3), codes[keep])
        if len(self._cell_cache) > 20000:
            self._cell_cache.clear()
        self._cell_cache[key] = out
        return out

    def stars_in_cone(self, ra_deg: float, dec_deg: float, radius_deg: float,
                      mag_limit: Optional[float] = None) -> dict:
        """Static stars within ``radius_deg``: dict of numpy arrays
        ``ra``, ``dec``, ``mag``, ``id``, sorted brightest first."""
        ra_deg = float(ra_deg) % 360.0
        dec_deg = float(dec_deg)
        radius_deg = float(radius_deg)
        lo_band = max(-90, int(math.floor(dec_deg - radius_deg)))
        hi_band = min(89, int(math.floor(dec_deg + radius_deg)))
        parts = []
        for band in range(lo_band, hi_band + 1):
            n_ra = self._n_ra_cells(band)
            width = 360.0 / n_ra
            edge = max(abs(band), abs(band + 1))
            if edge >= 89.5 or radius_deg >= 60:
                idxs = range(n_ra)
            else:
                cos_edge = math.cos(math.radians(min(edge, 89.5)))
                dra = min(180.0, radius_deg / max(cos_edge, 1e-6))
                first = int(math.floor((ra_deg - dra) / width))
                last = int(math.floor((ra_deg + dra) / width))
                if last - first + 1 >= n_ra:
                    idxs = range(n_ra)
                else:
                    idxs = sorted({i % n_ra for i in range(first, last + 1)})
            for idx in idxs:
                parts.append(self._cell(band, idx))
        if not parts:
            empty = np.array([])
            return {"ra": empty, "dec": empty, "mag": empty,
                    "id": np.array([], dtype=object)}
        ra = np.concatenate([p[0] for p in parts])
        dec = np.concatenate([p[1] for p in parts])
        mag = np.concatenate([p[2] for p in parts])
        codes = np.concatenate([p[3] for p in parts])
        limit = self.mag_limit if mag_limit is None else min(float(mag_limit), GEN_LIMIT)
        keep = mag <= limit
        keep[keep] = angular_sep_deg(ra_deg, dec_deg, ra[keep], dec[keep]) <= radius_deg
        order = np.argsort(mag[keep], kind="stable")
        return {"ra": ra[keep][order], "dec": dec[keep][order],
                "mag": mag[keep][order], "id": _ids(codes[keep][order])}

    # ── Variables ─────────────────────────────────────────────────────────

    def add_variable(self, var: Variable) -> Variable:
        with self._lock:
            self.variables.append(var)
        return var

    def nearest_variable(self, ra_deg: float, dec_deg: float,
                         within_deg: float) -> Optional[Variable]:
        with self._lock:
            best, best_sep = None, within_deg
            for v in self.variables:
                sep = float(angular_sep_deg(ra_deg, dec_deg, v.ra_deg, v.dec_deg))
                if sep <= best_sep:
                    best, best_sep = v, sep
            return best

    def plant(self, ra_deg: float, dec_deg: float,
              name: str = "") -> tuple[Variable, bool]:
        """Return the variable at this target, planting one if there is none
        within ``PLANT_MATCH_DEG``. Returns (variable, newly_planted).

        A re-centering nudge lands within that radius of the original target,
        so it never plants a second star.
        """
        near = self.nearest_variable(ra_deg, dec_deg, PLANT_MATCH_DEG)
        if near is not None:
            return near, False
        rng = np.random.default_rng(_seed_from_coords(ra_deg, dec_deg, self.seed))
        var = Variable(
            name=name or _sim_name(ra_deg, dec_deg),
            ra_deg=float(ra_deg) % 360.0, dec_deg=float(dec_deg),
            mean_mag=round(float(rng.uniform(10.5, 12.5)), 3),
            amplitude=round(float(rng.uniform(0.2, 1.2)), 3),
            period_d=round(float(rng.uniform(0.2, 5.0)), 4),
            phase0=round(float(rng.random()), 4),
            planted=True,
        )
        return self.add_variable(var), True

    def variables_in_cone(self, ra_deg: float, dec_deg: float,
                          radius_deg: float) -> list[Variable]:
        with self._lock:
            return [v for v in self.variables
                    if float(angular_sep_deg(ra_deg, dec_deg, v.ra_deg,
                                             v.dec_deg)) <= radius_deg]

    # ── Comparison catalog for photometry's "file" backend ────────────────

    def comparison_entries(self, ra_deg: float, dec_deg: float,
                           radius_deg: float, mag_min: float = 9.0,
                           mag_max: float = 14.5) -> list[dict]:
        """Static stars in the cone as photometry ``file`` catalog entries.

        Stars within 30 arcsec of a variable are left out, so a comparison
        never shares an aperture with the star being measured.
        """
        stars = self.stars_in_cone(ra_deg, dec_deg, radius_deg)
        vars_here = self.variables_in_cone(ra_deg, dec_deg, radius_deg + 0.1)
        out = []
        for ra, dec, mag, sid in zip(stars["ra"], stars["dec"],
                                     stars["mag"], stars["id"]):
            if not mag_min <= mag <= mag_max:
                continue
            if any(float(angular_sep_deg(ra, dec, v.ra_deg, v.dec_deg)) < 30 / 3600
                   for v in vars_here):
                continue
            out.append({"auid": str(sid), "ra_deg": round(float(ra), 7),
                        "dec_deg": round(float(dec), 7),
                        "mag_v": round(float(mag), 3), "mag_err": 0.01,
                        "source": "ttn-sim"})
        return out


class ComparisonCatalogFile:
    """A JSON file the node's ``file`` comparison backend reads.

    Every new field the simulator is pointed at adds its stars; the file is
    rewritten atomically so the node never reads half of it.
    """

    def __init__(self, path: str, sky: SkyModel, radius_deg: float = 1.0):
        self.path = path
        self.sky = sky
        self.radius_deg = radius_deg
        self._lock = threading.Lock()
        self._entries: dict = {}
        self._fields: list = []
        if path:
            self._write()

    def add_field(self, ra_deg: float, dec_deg: float) -> int:
        if not self.path:
            return 0
        with self._lock:
            for fra, fdec in self._fields:
                if float(angular_sep_deg(ra_deg, dec_deg, fra, fdec)) < 0.25:
                    return 0
            self._fields.append((ra_deg, dec_deg))
            added = 0
            for e in self.sky.comparison_entries(ra_deg, dec_deg, self.radius_deg):
                if e["auid"] not in self._entries:
                    self._entries[e["auid"]] = e
                    added += 1
            self._write()
            return added

    def _write(self) -> None:
        directory = os.path.dirname(os.path.abspath(self.path)) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".sim_catalog_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(list(self._entries.values()), fh)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def load_variables(path: str) -> list[Variable]:
    """Read extra variables from a JSON list of Variable fields."""
    with open(path, "r", encoding="utf-8") as fh:
        items = json.load(fh)
    return [Variable(**{k: v for k, v in item.items()
                        if k in Variable.__dataclass_fields__})
            for item in items]

