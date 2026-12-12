# SPDX-License-Identifier: FSL-1.1-ALv2
"""The Infisical store's `pacing` setting names a `freshkey.pacing` entry point; config never names code to import."""

import pytest

from freshkey.secret import RotationError
from freshkey.stores import infisical


def test_pacing_loads_only_a_registered_entry_point(monkeypatch):
    monkeypatch.setattr(infisical.installation, "infisical_settings", lambda: {"pacing": "os:getcwd"})
    infisical._pacing.cache_clear()
    try:
        with pytest.raises(RotationError, match="no freshkey.pacing plugin named 'os:getcwd'"):
            infisical._pacing()
    finally:
        infisical._pacing.cache_clear()
