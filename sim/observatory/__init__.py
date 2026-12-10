"""
A fake Seestar: an ASCOM Alpaca server backed by a simulated sky, mount and
camera, for testing the NodeAgent and the Telescope Net MCP without hardware.

The fleet digital twin in the parent ``sim`` package answers "how should the
scheduler share the fleet's nights?". This package answers a different
question: "does the whole nightly flow work against something that behaves
like a real telescope, faults included?". See ``README.md`` here.

Only numpy is needed; nothing here imports the NodeAgent or the cloud.
"""

from .errors import AlpacaError  # noqa: F401
from .sky import SkyModel, Variable  # noqa: F401
from .render import CameraProfile, PROFILES  # noqa: F401
