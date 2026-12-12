# SPDX-License-Identifier: FSL-1.1-ALv2
import json
from datetime import datetime, timezone

import httpx
import pytest

from freshkey import state
from freshkey.model import Location
from freshkey.providers import build
from freshkey.providers.base import Context
from freshkey.secret import RotationError, Secret
from freshkey.testing import FakeStore, from_entry

NOW = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
TOKEN = Location("dev", "/vendors/acme", "ACME_TOKEN")
ADMIN = Location("dev", "/vendors/acme-admin", "ACME_ADMIN")
SETTINGS = Location("dev", "/vendors/acme-admin", "ACME_SETTINGS")


def entry(credential_id, provider):
    return from_entry(
        {
            "id": credential_id,
            "vendor": "acme",
            "mechanism": "custom",
            "cadence": "1d",
            "soak": "10m",
            "locations": [str(TOKEN)],
            "consumers": [{"kind": "store-scope", "scope": "dev:/billing", "pickup": "restart"}],
            "copies_outside_store": [],
            "provider": {**provider, "admin": {"location": str(ADMIN)}, "verify_timeout_s": 0},
        }
    )


class Cloudflare:
    def __init__(self):
        self.tokens = {"t-old": "cf-old", "t-new": "cf-new", "t-other": "cf-other", "t-admin": "cf-admin"}
        self.deleted = []

    def __call__(self, request):
        bearer = request.headers["authorization"].removeprefix("Bearer ")
        token_id = request.url.path.rsplit("/", 1)[1]
        if token_id == "verify":
            found = [i for i, value in self.tokens.items() if value == bearer]
            if not found:
                return httpx.Response(401, json={"success": False})
            return httpx.Response(200, json={"success": True, "result": {"id": found[0], "status": "active"}})
        if request.method == "DELETE":
            self.deleted.append(token_id)
            del self.tokens[token_id]
            return httpx.Response(200, json={"success": True, "result": {}})
        if token_id in self.tokens:
            return httpx.Response(200, json={"success": True, "result": {"id": token_id, "status": "active"}})
        return httpx.Response(404, json={"success": False})


def test_cloudflare_deletes_only_the_token_the_pinned_old_value_verifies_as(state_dir):
    vendor = Cloudflare()
    store = FakeStore({str(TOKEN): "cf-new", str(ADMIN): "cf-admin", str(SETTINGS): "acme-account"})
    credential = entry("acme/cf", {"module": "cloudflare_api_token", "owner": "account", "account_id": str(SETTINGS)})
    provider = build(credential, Context(store=store, interactive=False, now=lambda: NOW))
    provider.http = httpx.Client(transport=httpx.MockTransport(vendor))
    pinned = {TOKEN: Secret("cf-old")}
    with pytest.raises(RotationError, match="t-other is not the pinned old token"):
        provider.revoke({"token_id": "t-other"}, pinned)
    assert vendor.deleted == []
    provider.revoke({"token_id": "t-old"}, pinned)
    assert vendor.deleted == ["t-old"]


class OpenAI:
    def __init__(self, prefix):
        engine = {"type": "service_account", "service_account": {"id": "sa-old", "name": f"{prefix}aaa"}}
        self.keys = {
            "k-old": ("oa-old", engine),
            "k-new": ("oa-new", {"type": "service_account", "service_account": {"id": "sa-new", "name": f"{prefix}bbb"}}),
            "k-other": ("oa-other", {"type": "user", "user": {"id": "u-1"}}),
        }
        self.deleted = []

    def __call__(self, request):
        bearer = request.headers["authorization"].removeprefix("Bearer ")
        if request.url.path == "/v1/models":
            return httpx.Response(200 if bearer in {value for value, _ in self.keys.values()} else 401)
        kind, name = request.url.path.split("/")[-2:]
        if request.method == "DELETE":
            self.deleted.append(name)
            self.keys.pop(name, None)
            return httpx.Response(204)
        if kind == "api_keys" and name in self.keys:
            return httpx.Response(200, json={"id": name, "owner": self.keys[name][1], "last_used_at": None})
        return httpx.Response(404)


def test_openai_deletes_only_a_key_of_its_own_project_and_service_accounts(state_dir):
    store = FakeStore(
        {str(TOKEN): "oa-new", str(ADMIN): "oa-admin", str(SETTINGS): json.dumps({"project_id": "proj-1"})}
    )
    credential = entry("acme/openai", {"module": "openai_project_key", "config": str(SETTINGS)})
    provider = build(credential, Context(store=store, interactive=False, now=lambda: NOW))
    vendor = OpenAI(provider.account_prefix())
    provider.http = httpx.Client(base_url=provider.host, transport=httpx.MockTransport(vendor))
    state.append(
        {
            "credential": credential.id,
            "mode": "execute",
            "action": "propagate",
            "new": {"project_id": "proj-1", "key_id": "k-new", "fps": {"token": Secret("oa-new").fp}},
        }
    )
    pinned = {TOKEN: Secret("oa-old")}
    for forged, refusal in [
        ({"project_id": "proj-1", "key_id": "k-other"}, "neither the bootstrap key nor owned by"),
        ({"project_id": "proj-1", "key_id": "k-new"}, "replacement key identity conflicts"),
        ({"project_id": "proj-1", "key_id": "k-old", "service_account_id": "sa-new"}, "not owned by service account"),
    ]:
        with pytest.raises(RotationError, match=refusal):
            provider.revoke(forged, pinned)
    assert vendor.deleted == []
    provider.revoke({"project_id": "proj-1", "key_id": "k-old", "service_account_id": "sa-old"}, pinned)
    assert vendor.deleted == ["k-old", "sa-old"]
