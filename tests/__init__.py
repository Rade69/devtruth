"""The tests must not depend on the Git settings of the machine they run on."""

import os
import sys
from pathlib import Path

_NOWHERE = str(Path(__file__).parent / "no-such-folder")
os.environ["GIT_CONFIG_GLOBAL"] = _NOWHERE
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
# With no global config file Git still reads the default ignore file from here.
os.environ["XDG_CONFIG_HOME"] = _NOWHERE
# Commands for the shell, in a form that both `sh` and Windows understand.
PYTHON = f'"{sys.executable}"'
SUCCEED = f"{PYTHON} -c pass"
