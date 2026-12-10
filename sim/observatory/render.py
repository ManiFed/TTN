"""
Turning a pointing into a camera frame.

The geometry is a plain gnomonic (TAN) projection with the image held in
numpy order, ``img[row, col]``. The FITS WCS for a frame centred on
(ra0, dec0) with roll ``theta`` and plate scale ``s`` (degrees per pixel) is

    CRVAL = (ra0, dec0)          CRPIX = (cx + 1, cy + 1)
    CD1_1 = -s cos θ   CD1_2 = s sin θ
    CD2_1 =  s sin θ   CD2_2 = s cos θ

so with θ = 0 north is up (increasing row) and east is left (decreasing
column), as on the sky. ``frame_wcs_header`` writes exactly this, and the
solver double recovers it, so the whole chain is self-consistent.

The photometric model (per exposure, in electrons):

    star  = t * 10 ** (-0.4 * (m - zero_point)) * transparency
    sky   = t * 10 ** (-0.4 * (sky_mag - zero_point)) * pixel_area_arcsec2
    noise = Poisson(star + sky + dark) + Normal(0, read_noise)
    ADU   = electrons / gain + bias, clipped to [0, max_adu]

Star images are pixel-integrated Gaussians, so a 2-3 pixel FWHM is sampled
correctly. A moving pointing during the exposure (no tracking, a slew, a
park) is rendered as a trail by stacking the star at each sampled pointing.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Optional, Sequence

import numpy as np

_erf = np.frompyfunc(math.erf, 1, 1)


@dataclass
class CameraProfile:
    """Sensor and optics of a simulated rig. Defaults are a ZWO Seestar S50."""

    model: str = "ZWO Seestar S50"
    sensor_name: str = "IMX462"
    width: int = 1080              # columns (ALPACA CameraXSize)
    height: int = 1920             # rows    (ALPACA CameraYSize)
    pixel_um: float = 2.9
    focal_mm: float = 250.0
    aperture_mm: float = 50.0
    sensor_type: int = 2           # ALPACA SensorType: 2 = RGGB mosaic
    bayer_response: tuple = (0.85, 1.0, 1.0, 0.75)   # R, G, G, B
    max_adu: int = 65535
    gain_e_per_adu: float = 1.0
    read_noise_e: float = 2.0
    bias_adu: float = 200.0
    dark_e_per_s: float = 0.05
    zero_point: float = 17.0       # magnitude giving 1 e-/s in total
    best_fwhm_px: float = 2.6      # in focus, good seeing
    mount_type: str = "alt_az"     # alt_az | equatorial
    max_exposure_s: float = 60.0

    @property
    def scale_arcsec(self) -> float:
        return 206.265 * self.pixel_um / self.focal_mm

    @property
    def scale_deg(self) -> float:
        return self.scale_arcsec / 3600.0

    @property
    def fov_deg(self) -> tuple:
        return (self.width * self.scale_deg, self.height * self.scale_deg)

    @property
    def half_diagonal_deg(self) -> float:
        w, h = self.fov_deg
        return 0.5 * math.hypot(w, h)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["scale_arcsec"] = round(self.scale_arcsec, 4)
        d["fov_deg"] = [round(v, 4) for v in self.fov_deg]
        return d


PROFILES = {
    "seestar_s50": CameraProfile(),
    "seestar_s30": CameraProfile(
        model="ZWO Seestar S30", sensor_name="IMX662", width=1080, height=1920,
        pixel_um=2.9, focal_mm=150.0, aperture_mm=30.0, zero_point=15.9,
        best_fwhm_px=2.4),
    # A mono cooled camera on an equatorial mount, for the non-Seestar path.
    "refractor_80": CameraProfile(
        model="80 mm refractor + mono CMOS", sensor_name="IMX533",
        width=1200, height=1200, pixel_um=3.76, focal_mm=480.0,
        aperture_mm=80.0, sensor_type=0, bayer_response=(1, 1, 1, 1),
        zero_point=18.1, best_fwhm_px=2.2, mount_type="equatorial",
        max_exposure_s=600.0, bias_adu=500.0, read_noise_e=1.5),
}


# ── Projection ────────────────────────────────────────────────────────────────

def project(ra_deg, dec_deg, ra0_deg: float, dec0_deg: float):
    """Gnomonic projection: standard coordinates (xi, eta) in degrees, and a
    mask of points in front of the tangent plane."""
    ra = np.radians(np.asarray(ra_deg, dtype=float))
    dec = np.radians(np.asarray(dec_deg, dtype=float))
    ra0, dec0 = math.radians(ra0_deg), math.radians(dec0_deg)
    cos_c = (math.sin(dec0) * np.sin(dec)
             + math.cos(dec0) * np.cos(dec) * np.cos(ra - ra0))
    front = cos_c > 1e-6
    cos_c = np.where(front, cos_c, 1.0)
    xi = np.cos(dec) * np.sin(ra - ra0) / cos_c
    eta = (math.cos(dec0) * np.sin(dec)
           - math.sin(dec0) * np.cos(dec) * np.cos(ra - ra0)) / cos_c
    return np.degrees(xi), np.degrees(eta), front


def deproject(xi_deg, eta_deg, ra0_deg: float, dec0_deg: float):
    """Inverse gnomonic projection: (ra, dec) in degrees."""
    xi = np.radians(np.asarray(xi_deg, dtype=float))
    eta = np.radians(np.asarray(eta_deg, dtype=float))
    ra0, dec0 = math.radians(ra0_deg), math.radians(dec0_deg)
    denom = math.cos(dec0) - eta * math.sin(dec0)
    ra = ra0 + np.arctan2(xi, denom)
    dec = np.arctan2(math.sin(dec0) + eta * math.cos(dec0),
                     np.sqrt(xi ** 2 + denom ** 2))
    return np.degrees(ra) % 360.0, np.degrees(dec)


def sky_to_pixel(ra_deg, dec_deg, ra0: float, dec0: float, roll_deg: float,
                 scale_deg: float, width: int, height: int):
    """(col, row, in_front) for sky positions, numpy (0-based) pixel order."""
    xi, eta, front = project(ra_deg, dec_deg, ra0, dec0)
    th = math.radians(roll_deg)
    u = xi * math.cos(th) - eta * math.sin(th)
    v = xi * math.sin(th) + eta * math.cos(th)
    cx, cy = (width - 1) / 2.0, (height - 1) / 2.0
    return cx - u / scale_deg, cy + v / scale_deg, front


def pixel_to_sky(col, row, ra0: float, dec0: float, roll_deg: float,
                 scale_deg: float, width: int, height: int):
    cx, cy = (width - 1) / 2.0, (height - 1) / 2.0
    u = -(np.asarray(col, dtype=float) - cx) * scale_deg
    v = (np.asarray(row, dtype=float) - cy) * scale_deg
    th = math.radians(roll_deg)
    xi = u * math.cos(th) + v * math.sin(th)
    eta = -u * math.sin(th) + v * math.cos(th)
    return deproject(xi, eta, ra0, dec0)


def frame_wcs_header(ra0: float, dec0: float, roll_deg: float,
                     scale_deg: float, width: int, height: int) -> dict:
    """FITS WCS cards for a frame (see the module docstring)."""
    th = math.radians(roll_deg)
    s = scale_deg
    return {
        "CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN",
        "CUNIT1": "deg", "CUNIT2": "deg",
        "CRVAL1": float(ra0) % 360.0, "CRVAL2": float(dec0),
        "CRPIX1": (width - 1) / 2.0 + 1.0, "CRPIX2": (height - 1) / 2.0 + 1.0,
        "CD1_1": -s * math.cos(th), "CD1_2": s * math.sin(th),
        "CD2_1": s * math.sin(th), "CD2_2": s * math.cos(th),
        "EQUINOX": 2000.0, "RADESYS": "ICRS",
    }


# ── Rendering ─────────────────────────────────────────────────────────────────

@dataclass
class Pointing:
    """Where the optical axis truly was at one moment of an exposure."""
    ra_deg: float
    dec_deg: float
    roll_deg: float = 0.0


@dataclass
class Conditions:
    """Everything about the sky and the optics that isn't geometry."""
    exposure_s: float = 10.0
    sky_mag_arcsec2: float = 19.5
    transparency: float = 1.0          # 1 clear, 0 overcast
    fwhm_px: float = 2.6
    light: bool = True                 # False: shutter/dark filter closed
    sources: list = field(default_factory=list)   # [(ra, dec, mag)] extras
    hot_pixels: int = 25
    seed: int = 0


def _star_stamp(x0: float, y0: float, sigma: float, half: int):
    """Pixel-integrated unit-flux Gaussian on a (2*half+1)^2 stamp."""
    ix, iy = int(round(x0)), int(round(y0))
    xs = np.arange(ix - half, ix + half + 1, dtype=float)
    ys = np.arange(iy - half, iy + half + 1, dtype=float)
    k = 1.0 / (math.sqrt(2.0) * sigma)
    fx = 0.5 * (_erf((xs + 0.5 - x0) * k).astype(float)
                - _erf((xs - 0.5 - x0) * k).astype(float))
    fy = 0.5 * (_erf((ys + 0.5 - y0) * k).astype(float)
                - _erf((ys - 0.5 - y0) * k).astype(float))
    return ix, iy, np.outer(fy, fx)


def render_frame(profile: CameraProfile, pointings: Sequence[Pointing],
                 stars: dict, cond: Conditions,
                 bin_x: int = 1, bin_y: int = 1,
                 roi: Optional[tuple] = None) -> np.ndarray:
    """Render one exposure as a float32 ADU array of shape (rows, cols).

    ``stars`` is a ``SkyModel.stars_in_cone`` dict (ra, dec, mag arrays);
    ``cond.sources`` adds variables at their current magnitude. ``pointings``
    samples the true optical axis across the exposure; more than one sample
    with different positions draws trails.
    """
    rng = np.random.default_rng(cond.seed & 0xFFFFFFFFFFFF)
    w, h = profile.width, profile.height
    e = np.zeros((h, w), dtype=np.float64)
    t = max(float(cond.exposure_s), 0.0)

    if cond.light and cond.transparency > 0 and pointings:
        ra = np.asarray(stars.get("ra", []), dtype=float)
        dec = np.asarray(stars.get("dec", []), dtype=float)
        mag = np.asarray(stars.get("mag", []), dtype=float)
        if cond.sources:
            extra = np.asarray(cond.sources, dtype=float).reshape(-1, 3)
            ra = np.concatenate([ra, extra[:, 0]])
            dec = np.concatenate([dec, extra[:, 1]])
            mag = np.concatenate([mag, extra[:, 2]])
        flux_e = t * np.power(10.0, -0.4 * (mag - profile.zero_point)) * cond.transparency
        sigma = max(cond.fwhm_px, 0.5) / 2.355
        half = max(3, int(math.ceil(4 * sigma)))
        n = len(pointings)
        for p in pointings:
            col, row, front = sky_to_pixel(ra, dec, p.ra_deg, p.dec_deg,
                                           p.roll_deg, profile.scale_deg, w, h)
            inside = (front & (col > -half) & (col < w + half)
                      & (row > -half) & (row < h + half) & (flux_e > 0.5 * n))
            for x0, y0, f in zip(col[inside], row[inside], flux_e[inside]):
                ix, iy, stamp = _star_stamp(float(x0), float(y0), sigma, half)
                x_lo, y_lo = ix - half, iy - half
                xa, ya = max(0, x_lo), max(0, y_lo)
                xb, yb = min(w, ix + half + 1), min(h, iy + half + 1)
                if xa >= xb or ya >= yb:
                    continue
                e[ya:yb, xa:xb] += (f / n) * stamp[ya - y_lo:yb - y_lo,
                                                   xa - x_lo:xb - x_lo]

    if cond.light:
        pix_area = profile.scale_arcsec ** 2
        sky_e = t * pix_area * 10.0 ** (-0.4 * (cond.sky_mag_arcsec2 - profile.zero_point))
        # Cloud scatters city light back down: a thick deck brightens the sky.
        sky_e *= 1.0 + 1.5 * (1.0 - max(0.0, min(1.0, cond.transparency)))
        e += sky_e
    e += profile.dark_e_per_s * t

    if profile.sensor_type >= 2:
        r, g1, g2, b = profile.bayer_response
        e[0::2, 0::2] *= r
        e[0::2, 1::2] *= g1
        e[1::2, 0::2] *= g2
        e[1::2, 1::2] *= b

    electrons = rng.poisson(np.clip(e, 0, None)).astype(np.float64)
    electrons += rng.normal(0.0, profile.read_noise_e, size=electrons.shape)
    adu = electrons / profile.gain_e_per_adu + profile.bias_adu
    if cond.hot_pixels:
        hp = np.random.default_rng(1234)   # hot pixels don't move between frames
        ys = hp.integers(0, h, cond.hot_pixels)
        xs = hp.integers(0, w, cond.hot_pixels)
        adu[ys, xs] += hp.uniform(2000, 20000, cond.hot_pixels) * min(1.0, t / 10.0 + 0.1)
    adu = np.clip(adu, 0, profile.max_adu)

    if roi is not None:
        x0, y0, nx, ny = roi
        adu = adu[y0 * bin_y:(y0 + ny) * bin_y, x0 * bin_x:(x0 + nx) * bin_x]
    if bin_x > 1 or bin_y > 1:
        hh = adu.shape[0] // bin_y * bin_y
        ww = adu.shape[1] // bin_x * bin_x
        adu = adu[:hh, :ww].reshape(hh // bin_y, bin_y, ww // bin_x, bin_x).sum(axis=(1, 3))
        adu = np.clip(adu, 0, profile.max_adu)
    return adu.astype(np.float32)


def sky_brightness(sun_alt_deg: float, dark_sky_mag: float = 19.5) -> float:
    """Sky surface brightness (mag/arcsec²) from the sun's altitude.

    Full dark below -18°, brightening ~1 mag per 1.5° through twilight, and
    a blinding daytime sky above the horizon.
    """
    if sun_alt_deg <= -18.0:
        return dark_sky_mag
    if sun_alt_deg >= 0.0:
        return 4.0
    return min(dark_sky_mag, dark_sky_mag + (sun_alt_deg + 18.0) / -1.2)
