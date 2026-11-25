# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests. The user's own settings (game controls profiles) stay out of them."""
import atexit
import os
import shutil
import tempfile

_config = tempfile.mkdtemp(prefix="palemu-tests-")
os.environ["XDG_CONFIG_HOME"] = _config
atexit.register(shutil.rmtree, _config, True)
