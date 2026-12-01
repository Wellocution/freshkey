# SPDX-License-Identifier: FSL-1.1-ALv2
import threading
from datetime import datetime, timedelta, timezone

import pytest

from freshkey import demo_vendor, runner
from freshkey.model import Location
from freshkey.providers import http_token_blocker
from freshkey.providers.base import Context
from freshkey.secret import Secret
from freshkey.testing import FakeStore, from_entry

NOW = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)
TOKEN = Location("prod", "/billing", "ACME_API_TOKEN")
ADMIN = Location("prod", "/acme-admin", "ACME_ADMIN_TOKEN")


@pytest.fixture
def vendor_url():
    server = demo_vendor.server(port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def quickstart_entry(base_url: str):
    return from_entry(
        {
            "id": "acme-api-token",
            "vendor": "acme",
            "mechanism": "custom",
            "cadence": "7d",
            "soak": "10m",
            "locations": [str(TOKEN)],
            "consumers": [{"kind": "store-scope", "scope": "prod:/billing", "pickup": "restart"}],
            "copies_outside_store": [],
            "provider": {
                "module": "http_token",
                "base_url": base_url,
                "management_token": str(ADMIN),
                "mint": {"path": "/v1/keys", "body": {"name": "freshkey", "scopes": ["billing:write"]}, "value": "data.secret", "id": "data.id"},
                "verify": {"path": "/v1/me"},
                "list": {"path": "/v1/keys", "items": "data", "id": "id"},
                "revoke": {"path": "/v1/keys/{id}"},
                "legacy_id": demo_vendor.SEED_ID,
                "legacy_fp": Secret(demo_vendor.SEED_KEY).fp,
                "sync_wait_s": 0,
            },
        }
    )


def test_the_quickstart_provider_block_rotates_and_revokes_against_the_demo_vendor(vendor_url, state_dir):
    store = FakeStore({str(TOKEN): demo_vendor.SEED_KEY, str(ADMIN): demo_vendor.ADMIN_TOKEN})
    ctx = Context(store=store, interactive=False, now=lambda: NOW)
    credential = quickstart_entry(vendor_url)
    rotated = runner.rotate(credential, ctx, execute=True)
    assert rotated["old"]["key_id"] == demo_vendor.SEED_ID
    assert store.get_secret(TOKEN).value.reveal() != demo_vendor.SEED_KEY
    ctx.now = lambda: NOW + timedelta(minutes=11)
    assert runner.revoke(credential, ctx, execute=True)["revoked"] == [f"deleted old key {demo_vendor.SEED_ID}"]


@pytest.mark.parametrize(
    "base_url, allowed",
    [
        ("http://127.0.0.1:8765", True),
        ("http://api.vendor.example", False),
        ("http://127.0.0.1.vendor.example", False),
        ("http://user@127.0.0.1:8765", False),
    ],
)
def test_plain_http_reaches_only_this_machine(base_url, allowed):
    problem = http_token_blocker(quickstart_entry(base_url))
    assert (problem is None) is allowed, problem
