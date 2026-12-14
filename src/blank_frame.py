"""
Detect frames with no light on the sensor (issue #202).

A capped, closed-arm or dewed-over telescope returns flat noise plus hot
pixels.  Without this check that surfaces much later, as an ASTAP timeout or a
photometry rejection that sends the operator after the wrong cause.
"""

import logging
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

REASON_CODE = "no_light_reaching_sensor"

MIN_SIZE_PX = 64         # smaller arrays are not science frames
MIN_EXPOSURE_S = 2.0     # shorter frames can legitimately show no stars
MAX_STARS = 2            # a couple of noise peaks or warm pixel pairs
# p99.9 of Gaussian noise sits about 3.1 sigma above the median.
FLAT_SPREAD_SIGMA = 6.0
# Block size for the smeared-light check.  Averaging 8x8 pixels cuts the noise
# eightfold but keeps a star trail's light, so trails stand out once binned.
TRAIL_BIN_PX = 8
TRAIL_BG_BLOCKS = 9       # median window, in blocks, for the smooth background
TRAIL_BLOCK_SIGMA = 4.0   # a block this far above the binned noise holds light
MIN_SMEARED_PATCHES = 3   # patches of 2+ such blocks: one or two can be warm pixels
MAX_LIT_BLOCKS = 2000


def _hot_pixel_mask(data: np.ndarray, median: float, std: float) -> np.ndarray:
    """Bright pixels with no bright neighbour: a star always spills into one."""
    excess = data - median
    padded = np.pad(excess, 1, mode="edge")
    h, w = data.shape
    neighbour = np.full(data.shape, -np.inf, dtype=excess.dtype)
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            if (dy, dx) != (1, 1):
                np.maximum(neighbour, padded[dy:dy + h, dx:dx + w], out=neighbour)
    return (excess > 8.0 * std) & (neighbour < 0.2 * excess)


def _smeared_light(lum: np.ndarray) -> bool:
    """True when the frame holds several smeared patches of light.

    A trailed star spreads its light over tens of pixels, so no single pixel
    stands out and the star finder sees nothing round.  Averaged over 8x8
    blocks, the trail keeps its level while the noise drops eightfold, so it
    shows as a run of neighbouring blocks far above the binned noise.  The
    smooth background (amp glow, a gradient) is taken off first so that a
    capped sensor with glow in its corners or bias bands along its columns or
    rows still reads as flat; a stray warm pixel lifts one block, two at most
    where it sits on a block edge.
    """
    from astropy.stats import sigma_clipped_stats
    from scipy import ndimage

    b = TRAIL_BIN_PX
    h, w = lum.shape
    h2, w2 = (h // b) * b, (w // b) * b
    if h2 < 4 * b or w2 < 4 * b:
        return False
    binned = lum[:h2, :w2].reshape(h2 // b, b, w2 // b, b).mean(axis=(1, 3))
    # Column and row bias bands run the whole sensor; a trail lifts only a few
    # blocks of any column or row, so their medians are the bias alone.
    binned = binned - np.median(binned, axis=0, keepdims=True)
    binned = binned - np.median(binned, axis=1, keepdims=True)
    resid = binned - ndimage.median_filter(binned, size=TRAIL_BG_BLOCKS, mode="nearest")
    _, med, std = sigma_clipped_stats(resid, sigma=3.0)
    if not std > 0:
        return False
    lit = resid - med > TRAIL_BLOCK_SIGMA * std
    if int(lit.sum()) > MAX_LIT_BLOCKS:
        return True  # far more light than a few warm pixels can make
    labels, n = ndimage.label(lit, structure=np.ones((3, 3), dtype=bool))
    if n == 0:
        return False
    sizes = np.bincount(labels.ravel())[1:]
    return int((sizes >= 2).sum()) >= MIN_SMEARED_PATCHES


def inspect_frame(image, exposure_s: Optional[float] = None,
                  full_scale: Optional[float] = None) -> Optional[dict]:
    """Return a report if *image* shows no light from the sky, else None.

    The report holds ``reason_code``, ``message``, ``median``, ``p999``,
    ``star_count`` and ``hot_pixel_count``.  Never raises: a frame that cannot
    be judged is treated as normal.
    """
    try:
        if exposure_s is not None and float(exposure_s) < MIN_EXPOSURE_S:
            return None
        data = np.asarray(image, dtype=np.float32)
        if data.ndim == 3:
            data = data[0]
        if data.ndim != 2 or min(data.shape) < MIN_SIZE_PX:
            return None

        from astropy.stats import sigma_clipped_stats
        from photutils.detection import DAOStarFinder
        from src.telescope_specs import bayer_luminance

        median = float(np.median(data))
        if full_scale and median > 0.5 * float(full_scale):
            return None  # washed out, so light is certainly arriving
        p999 = float(np.percentile(data, 99.9))
        _, _, raw_std = sigma_clipped_stats(data, sigma=3.0)

        hot = _hot_pixel_mask(data, median, max(float(raw_std), 1.0))
        cleaned = np.where(hot, median, data)
        # Averaging 2x2 removes a colour sensor's checkerboard; harmless on mono.
        lum = bayer_luminance(cleaned)
        _, lum_median, lum_std = sigma_clipped_stats(lum, sigma=3.0)
        stars = 0
        if lum_std > 0:
            if np.percentile(lum, 99.9) - lum_median > FLAT_SPREAD_SIGMA * lum_std:
                return None  # real structure in the frame
            found = DAOStarFinder(fwhm=4.0, threshold=7.0 * lum_std,
                                  exclude_border=True)(lum - lum_median)
            stars = 0 if found is None else len(found)
        if stars > MAX_STARS:
            return None
        if _smeared_light(lum):
            # Light is arriving but spread out: trails from a mount that is
            # not tracking, or a badly defocused field.  Calling that "no
            # light" sends the operator to the lens cap.
            return None

        return {
            "reason_code": REASON_CODE,
            "message": (
                "No light reaching the sensor (no stars, flat noise) — "
                "check lens cap, arm/cover, dew, filter or thick cloud"
            ),
            "median": round(median, 1),
            "p999": round(p999, 1),
            "star_count": stars,
            "hot_pixel_count": int(hot.sum()),
        }
    except Exception as exc:
        logger.debug("Blank-frame check failed: %s", exc)
        return None
