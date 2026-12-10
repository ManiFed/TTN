"""Import the science libraries once, on one thread, at startup.

Most of the node imports astropy, photutils and scipy inside the function that
needs them, and those functions run on capture, stacking and photometry
threads. Two threads importing these packages for the first time at once can
each see the other's half-built module and fail with "cannot import name ...
from partially initialized module" (issue #238: a whole stack lost).
Importing them here, before the dashboard starts any thread, removes the race.

``astroquery.gaia`` is left out on purpose: importing it contacts the Gaia
server. Its parts that can load offline are listed instead.
"""

import importlib
import logging

logger = logging.getLogger(__name__)

MODULES = (
    "astropy.stats",
    "astropy.time",
    "astropy.units",
    "astropy.coordinates",
    "astropy.io.fits",
    "astropy.table",
    "astropy.wcs",
    "astropy.wcs.utils",
    "scipy.ndimage",
    "photutils.aperture",
    "photutils.centroids",
    "photutils.detection",
    "photutils.psf",
    "astroquery.vizier",
    "astroquery.utils.tap",
)


def preload() -> None:
    for name in MODULES:
        try:
            importlib.import_module(name)
        except Exception:
            # The node still starts; whatever needs this module reports it.
            logger.exception("Could not load %s at startup", name)


preload()
