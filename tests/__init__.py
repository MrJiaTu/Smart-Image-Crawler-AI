"""Load application defaults without reading developer credentials or data."""

import os
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

with TemporaryDirectory() as temp, chdir(temp), patch.dict(os.environ, clear=True):
    Path("config.env").touch()
    import config
