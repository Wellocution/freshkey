# SPDX-License-Identifier: FSL-1.1-ALv2
import os
from pathlib import Path

import pytest

from freshkey import installation
from freshkey.testing import (  # noqa: F401
    cutover_passes,
    fresh_kill_switch_read,
    journal_file,
    local_pg,
    no_real_browser,
    no_real_subprocess,
    state_dir,
    transient_waits,
)

from .conformance import api_conformance  # noqa: F401

INSTALLATION = Path(__file__).resolve().parent / "installation"
os.environ[installation.CONFIG_ENV] = str(INSTALLATION / "freshkey.yaml")


@pytest.fixture
def chosen_config(monkeypatch):
    """A test's `--config` chooses the installation until the test ends."""
    monkeypatch.setattr(installation, "_chosen", None)
    yield
    installation.settings.cache_clear()
