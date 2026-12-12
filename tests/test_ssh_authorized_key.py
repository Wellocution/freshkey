# SPDX-License-Identifier: FSL-1.1-ALv2
"""Config values that reach the ssh and aws argv are plain words: none is read as an option."""

from types import SimpleNamespace

import pytest

from freshkey.contrib.providers import ssh_authorized_key_blocker
from freshkey.secret import RotationError


@pytest.mark.parametrize(
    "provider",
    [
        {"instance": "i-0abc", "address": "-oProxyCommand=touch /tmp/x"},
        {"instance": "--endpoint-url=https://elsewhere.test", "address": "10.0.0.7"},
        {"instance": "i-0abc", "address": "10.0.0.7\nhost.example.test ssh-ed25519 AAAA"},
    ],
)
def test_an_option_like_or_multiline_value_is_a_registry_error(provider):
    assert "must not start with -" in ssh_authorized_key_blocker(SimpleNamespace(provider=provider))


def test_an_option_like_login_user_is_refused_before_any_argv(monkeypatch):
    ssh_authorized_key = pytest.importorskip("freshkey.contrib.providers.ssh_authorized_key")
    monkeypatch.setattr(
        ssh_authorized_key.installation,
        "provider_settings",
        lambda name: {"login_user": "-oProxyCommand=touch /tmp/x", "document": "AcmeSshKeyV1"},
    )
    with pytest.raises(RotationError, match="login_user"):
        ssh_authorized_key.login_user()
