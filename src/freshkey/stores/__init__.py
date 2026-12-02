# SPDX-License-Identifier: FSL-1.1-ALv2
"""The first-party stores (`freshkey.stores` entry points). Light: the offline check reads these specs, and a store
module is imported only when its store is built or `freshkey grants` asks it for its grants."""

from collections.abc import Sequence
from itertools import combinations

from ..interfaces import StoreCapabilities
from ..plugins import StoreSpec
from ..secret import RotationError

INFISICAL = StoreSpec(
    "freshkey.stores.infisical:from_settings", StoreCapabilities(versioned=True, references=True, topology=True)
)
ENV_FILES = StoreSpec(
    "freshkey.stores.env_file:from_settings", StoreCapabilities(versioned=False, references=False, topology=False)
)
AWS_SECRETS_MANAGER = StoreSpec(
    "freshkey.stores.aws_secrets_manager:from_settings",
    StoreCapabilities(versioned=True, references=False, topology=False),
    "freshkey.stores.aws_secrets_manager:settings_permissions",
    throwaway=True,
)
GCP_SECRET_MANAGER = StoreSpec(
    "freshkey.stores.gcp_secret_manager:from_settings",
    StoreCapabilities(versioned=True, references=False, topology=False),
    "freshkey.stores.gcp_secret_manager:settings_permissions",
    throwaway=True,
)
KUBERNETES = StoreSpec(
    "freshkey.stores.kubernetes:from_settings",
    StoreCapabilities(versioned=False, references=False, topology=False),
    "freshkey.stores.kubernetes:settings_permissions",
    throwaway=True,
)
VAULT_KV2 = StoreSpec(
    "freshkey.stores.vault_kv2:from_settings",
    StoreCapabilities(versioned=True, references=False, topology=False),
    "freshkey.stores.vault_kv2:settings_permissions",
    throwaway=True,
)


def refuse_overlapping_lanes(kind: str, lanes: dict[str, tuple[object, Sequence]]) -> None:
    """Two environments in one scope whose prefixes are equal or one starts the other could name the same secret:
    `a/` and `a/b/` both reach `a/b/x`. A prefix is a string where the store concatenates, segments where it joins."""
    for (env, (scope, prefix)), (other, (other_scope, other_prefix)) in combinations(sorted(lanes.items()), 2):
        shorter = min(len(prefix), len(other_prefix))
        if scope == other_scope and prefix[:shorter] == other_prefix[:shorter]:
            raise RotationError(
                f"{kind}: environments {env} and {other} could name the same secret; where they share a scope, give "
                "each a prefix that neither equals nor starts the other's"
            )
