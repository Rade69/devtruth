"""The tests must not depend on the Git settings of the machine they run on."""

import os

os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
# With no global config file Git still reads the default ignore file from here.
os.environ["XDG_CONFIG_HOME"] = os.devnull
