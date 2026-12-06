import os as _os
from pathlib import Path as _Path

import keyring as _keyring

from tests.memory_keyring import MemoryKeyring as _MemoryKeyring

# Never touch the developer's real keychain. The environment variables carry the
# same rule into subprocesses (MCP servers, fuzz seeds) that tests start.
_keyring.set_keyring(_MemoryKeyring())
_os.environ["PYTHON_KEYRING_BACKEND"] = "tests.memory_keyring.MemoryKeyring"
_os.environ["PYTHONPATH"] = _os.pathsep.join(
    filter(None, [str(_Path(__file__).resolve().parent.parent),
                  _os.environ.get("PYTHONPATH")]))
