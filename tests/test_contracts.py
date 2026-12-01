# SPDX-License-Identifier: FSL-1.1-ALv2
from datetime import datetime, timedelta, timezone

import pytest

from freshkey import journal, kill_switch
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.testing import (
    ConsumerContract,
    FakeConsumer,
    FakeS3,
    FakeSsm,
    FakeStore,
    FakeVendor,
    JournalContract,
    KillSwitchContract,
    ProviderContract,
    from_entry,
    install_fake_provider,
)

ROTATED_AT = datetime(2026, 9, 1, 12, tzinfo=timezone.utc)
SOURCES = ["prod:/orders-api:ORDERS_TOKEN", "staging:/orders-api:ORDERS_TOKEN"]


class TestSsmKillSwitch(KillSwitchContract):
    @pytest.fixture
    def ssm(self, monkeypatch):
        fake = FakeSsm("/freshkey-tests/paused")
        monkeypatch.setattr(kill_switch, "aws", fake)
        return fake

    @pytest.fixture
    def switch(self, ssm):
        return kill_switch.SsmParameterKillSwitch(ssm.name, "us-east-1")

    @pytest.fixture
    def make_unreadable(self, ssm):
        return lambda: setattr(ssm, "value", None)


class TestFileJournal(JournalContract):
    @pytest.fixture
    def path(self, tmp_path):
        return tmp_path / "journal.jsonl"

    @pytest.fixture
    def journal(self, path):
        return journal.FileJournal(path)

    @pytest.fixture
    def second_writer(self, path):
        return journal.FileJournal(path)

    @pytest.fixture
    def interleave(self, second_writer):
        return second_writer.append


class TestS3Journal(JournalContract):
    @pytest.fixture
    def s3(self, monkeypatch):
        fake = FakeS3("freshkey-tests-journal", "journal.jsonl")
        monkeypatch.setattr(journal, "aws", fake)
        return fake

    @pytest.fixture
    def journal(self, s3, tmp_path):
        return journal.S3Journal("s3://freshkey-tests-journal/journal.jsonl", "us-east-1", tmp_path / "ours")

    @pytest.fixture
    def second_writer(self, s3, tmp_path):
        return journal.S3Journal("s3://freshkey-tests-journal/journal.jsonl", "us-east-1", tmp_path / "theirs")

    @pytest.fixture
    def interleave(self, s3):
        return lambda record: s3.interleave.append(journal.json.dumps(record, sort_keys=True) + "\n")


class TestFakeProvider(ProviderContract):
    rotated_at = ROTATED_AT
    revoke_at = ROTATED_AT + timedelta(days=8)

    @pytest.fixture
    def vendor(self, monkeypatch):
        return install_fake_provider(monkeypatch, vendor=FakeVendor(quota=2))

    @pytest.fixture
    def credential(self):
        return from_entry(
            {
                "id": "orders-api",
                "vendor": "orders",
                "mechanism": "custom",
                "locations": SOURCES,
                "consumers": [{"kind": "plain", "name": "orders workers", "pickup": "next-run"}],
                "copies_outside_store": [],
                "soak": "7d",
                "provider": {"module": "fake_vendor", "sync_wait_s": 0},
            }
        )

    @pytest.fixture
    def store(self, vendor, credential):
        _, value = vendor.issue(credential.id)
        return FakeStore({source: value for source in SOURCES})

    @pytest.fixture
    def live(self, vendor, credential):
        return lambda: set(vendor.live.get(credential.id, {}))

    @pytest.fixture
    def break_verify(self, vendor, credential):
        return lambda: vendor.fail("verify", credential.id)


class TestFakeConsumer(ConsumerContract):
    @pytest.fixture
    def consumer(self):
        return FakeConsumer()

    @pytest.fixture
    def target(self):
        return {"kind": "fake", "name": "orders-worker", "sources": SOURCES}

    @pytest.fixture
    def invalid_target(self):
        return {"kind": "fake", "name": "", "sources": SOURCES}

    @pytest.fixture
    def pickup_ctx(self):
        store = FakeStore({source: f"value-{index}" for index, source in enumerate(SOURCES)})
        return Context(store=store, interactive=False, now=lambda: ROTATED_AT, out=lambda line: None)

    @pytest.fixture
    def credential(self):
        return from_entry({"id": "orders-api", "locations": SOURCES, "consumers": [{"kind": "plain", "name": "orders workers", "pickup": "redeploy"}]})

    @pytest.fixture
    def drift(self, consumer, pickup_ctx):
        def redeploy_elsewhere():
            pickup_ctx.store.put(Location.parse(SOURCES[0]), "changed outside")
            consumer.live["orders-worker"] = ["another-revision"]

        return redeploy_elsewhere
