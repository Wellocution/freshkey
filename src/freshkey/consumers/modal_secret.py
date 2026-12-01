# SPDX-License-Identifier: FSL-1.1-ALv2
"""Modal named-secret pickup: merge source values into a hand-set `modal.Secret.from_name` secret, then roll the
app over, since containers read the secret only at start. A memory-snapshot app restores the
environment it was snapshotted with, so its pickup names a `dict` too: containers read that Dict after each restore."""

import re

import modal

from .. import shared_reads
from ..secret import RotationError, Secret
from ..store import resolved_value

# The one Dict entry: the merged mapping in one write, so a restore never reads half of a pair.
DICT_ENTRY = "credentials"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def validate(target):
    keys = target["keys"]
    if not isinstance(keys, dict) or set(keys) != set(target["sources"]):
        raise RotationError("modal-secret keys must map every source")
    if any(not isinstance(k, str) or not _ENV_KEY.fullmatch(k) for k in keys.values()):
        raise RotationError("modal-secret keys must be environment variable names")
    if len(set(keys.values())) != len(keys):
        raise RotationError("modal-secret keys must be distinct")
    for field in ("environment", "secret", "app", *(["dict"] if "dict" in target else [])):
        if not isinstance(target[field], str) or not _NAME.fullmatch(target[field]):
            raise RotationError(f"modal-secret {field} is not a Modal name")


def _client(infisical):
    from .modal import modal_locations

    token_id, token_secret = (
        resolved_value(infisical, location).reveal() for location in modal_locations()
    )
    if not token_id or not token_secret:
        raise RotationError("Modal pickup credential is empty")
    return modal.Client.from_credentials(token_id, token_secret)


def _dict(infisical, target):
    store = modal.Dict.from_name(target["dict"], environment_name=target["environment"])
    store.hydrate(client=_client(infisical))
    return store


def write(infisical, target, values):
    """Merge only the mapped keys into the named secret, and into the pickup's Dict entry when it names one."""
    mapped = {target["keys"][source]: value.reveal() for source, value in values.items()}
    secret = modal.Secret.from_name(
        target["secret"], environment_name=target["environment"]
    )
    try:
        secret.hydrate(client=_client(infisical))
        secret.update(mapped)
        if "dict" in target:
            store = _dict(infisical, target)
            store.put(DICT_ENTRY, {**_entry(store, target), **mapped})
    except modal.exception.Error as error:
        # Modal errors name the secret and the failing call, never the submitted values.
        raise RotationError(
            f"Modal secret {target['secret']} update failed: {type(error).__name__}"
        ) from None


def _entry(store, target) -> dict:
    stored = store.get(DICT_ENTRY) or {}
    if not isinstance(stored, dict):
        raise RotationError(f"Modal dict {target['dict']} entry {DICT_ENTRY} is not a mapping")
    return stored


def _stored_fps(infisical, target):
    try:
        stored = _entry(_dict(infisical, target), target)
    except modal.exception.Error as error:
        raise RotationError(
            f"Modal dict {target['dict']} read failed: {type(error).__name__}"
        ) from None
    return {key: Secret(value).fp for key, value in stored.items()}


def dict_holds(infisical, target, values):
    """Whether the pickup's Dict holds these values under its keys, compared by fingerprint; other keys may share the
    entry. Pickups naming one Dict share a round's read of it."""
    stored = shared_reads.read(
        ("modal-dict", target["environment"], target["dict"]),
        lambda: _stored_fps(infisical, target),
    )
    return all(
        stored.get(target["keys"][source]) == value.fp for source, value in values.items()
    )
