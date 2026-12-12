# SPDX-License-Identifier: FSL-1.1-ALv2
"""The hourly retirement pass: it revokes once the soak ends, skips while a window holds the lock, and retries what a
revoke left at a `revoke_cleanup` consumer until it is removed."""

import fcntl
import os
from datetime import timedelta
from types import SimpleNamespace

import pytest

from freshkey import cli, pickup, retirement, state, window
from freshkey.model import Location
from freshkey.secret import RotationError
from freshkey.testing import from_document

from . import test_window
from .test_window import CONFIG, START, FakeVendor, entry

world = test_window.world


def soaked(world, cid):
    location = f"prod:/vendors/{cid}:KEY"
    world.fake.put(Location.parse(location), "initial-value")
    return {"credentials": [entry(cid, "R3", [location], cadence="1d", soak="10m")]}


def retire(world, registry):
    units, _ = window.plan_units(from_document(registry))
    return retirement.retire(world.ctx, units, window.Window(world.ctx, CONFIG, True))


def test_the_window_leaves_the_soak_and_the_pass_revokes_once_it_ends(world):
    registry = soaked(world, "short")
    [rotated] = world.run(registry=registry)["outcomes"]
    assert (rotated.status, rotated.actions) == ("done", ["rotated"])
    assert world.clock() == START and FakeVendor.revoked == []
    world.clock.offset = timedelta(minutes=9)
    assert retire(world, registry) == []
    world.clock.offset = timedelta(minutes=10)
    [retired] = retire(world, registry)
    assert (retired.status, retired.actions) == ("done", ["revoked"])
    assert FakeVendor.revoked == ["short"] and state.pending_propagation("short") is None


def test_a_pass_skips_while_the_lock_is_held_and_a_window_waits_for_it(world, monkeypatch):
    path = retirement.lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    holder = os.open(path, os.O_RDWR | os.O_CREAT)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        assert retirement.run(from_document(soaked(world, "short"))) == (0, None)
        monkeypatch.setattr(retirement.time, "sleep", lambda seconds: None)
        with pytest.raises(retirement.Busy):
            with retirement.window_lock(timedelta(0)):
                pass
    finally:
        os.close(holder)
    with retirement.window_lock(None):
        pass


def test_the_lock_creates_the_state_directory_private_under_any_umask(state_dir):
    previous = os.umask(0)
    try:
        with retirement.window_lock(None):
            pass
    finally:
        os.umask(previous)
    assert state_dir.stat().st_mode & 0o777 == 0o700


def test_retire_needs_execute():
    with pytest.raises(SystemExit):
        cli.main(["window", "--retire"])


def test_a_cleanup_a_revoke_left_is_retried_until_it_is_removed(world, monkeypatch):
    class Copy:
        revoke_cleanup = frozenset({"fake_vendor"})
        calls = []
        fail = True

        def after_revoke(self, ctx, target, old):
            self.calls.append(target["name"])
            if self.fail:
                raise RotationError("vendor 503")

    copy = Copy()
    monkeypatch.setattr(pickup, "consumers", lambda: {"copy": copy})
    credential = from_document(soaked(world, "short")).credentials[0]
    state.append({
        "credential": "short", "module": "fake_vendor", "mode": "execute", "action": "revoke",
        "propagation_ts": START.isoformat(), "old": {}, "cleanup_targets": [{"kind": "copy", "name": "app"}],
    })
    with pytest.raises(RotationError, match="vendor 503"):
        retirement.retry_cleanups(world.ctx, credential)
    monkeypatch.setattr(window, "revoke_pending", lambda *a: ("revoked", window.Outcome("short", "prod", "stopped", stop=True)))
    monkeypatch.setattr(state, "pending_propagations", lambda cid: [{"old": {}}])
    outcomes = retirement.sweep(world.ctx, window.Unit(credential, "prod"), None)
    assert [(o.status, o.stop) for o in outcomes] == [("stopped", True), ("error", False)]
    copy.fail = False
    retirement.retry_cleanups(world.ctx, credential)
    retirement.retry_cleanups(world.ctx, credential)
    assert copy.calls == ["app", "app", "app"]


def unit_of(cid, env):
    return window.Unit(SimpleNamespace(id=cid, module="fake_vendor"), env)


def checks_of(health=(), unread=()):
    return SimpleNamespace(
        after_step=lambda *a, **k: False,
        recover_deploys=lambda unit: None,
        deploy_env=lambda env: ([], []),
        roll_back_failed_deploys=lambda: None,
        sit_out=lambda units: (units, []),
        budget_cut=set(),
        health_failures=list(health),
        deploys=[],
        notes=[],
        unread=set(unread),
    )


def one_unit_pass(monkeypatch, unit, checks):
    monkeypatch.setattr(window, "plan_units", lambda reg: ([unit], []))
    monkeypatch.setattr(window, "kill_switch_stop", lambda fresh=False: None)
    monkeypatch.setattr(state, "pending_propagations", lambda cid: [{"old": {}}])
    monkeypatch.setattr(retirement.installation, "secret_store", lambda: object())
    monkeypatch.setattr(retirement, "Context", lambda *a, **k: SimpleNamespace(now=lambda: START, store=None, non_standard_readers=set()))
    monkeypatch.setattr(retirement.cutover, "step_reach", lambda store: None)
    monkeypatch.setattr(window, "Window", lambda *a: checks)
    posts = []
    monkeypatch.setattr(retirement.installation, "event_sink", lambda store: SimpleNamespace(summary=posts.append))
    return posts


@pytest.mark.parametrize("stop", ["paused", "unreadable"])
def test_a_kill_switch_is_posted_once_then_the_pass_stops_before_a_store_session(monkeypatch, state_dir, stop):
    switch = [stop]
    monkeypatch.setattr(window, "plan_units", lambda reg: ([unit_of("acme/follower", "dev")], []))
    monkeypatch.setattr(window, "kill_switch_stop", lambda fresh=False: switch[0])
    monkeypatch.setattr(window, "Window", lambda *a: checks_of())
    monkeypatch.setattr(retirement, "retire", lambda ctx, units, checks: [])
    posts = []
    monkeypatch.setattr(retirement.installation, "event_sink", lambda store: SimpleNamespace(summary=posts.append))
    store = [lambda: object()]
    monkeypatch.setattr(retirement.installation, "secret_store", lambda: store[0]())
    assert retirement.run(None)[0] == 1
    assert len(posts) == 1 and f"hourly retirement stopped: {stop}" in posts[0]
    store[0] = lambda: pytest.fail("must not open a store session")
    assert retirement.run(None)[0] == 0 and len(posts) == 1
    store[0] = lambda: object()
    switch[0] = None
    assert retirement.run(None)[0] == 0 and len(posts) == 1
    switch[0] = stop
    assert retirement.run(None)[0] == 1 and len(posts) == 2


@pytest.mark.parametrize(
    "result,status,health,notify,exit_code",
    [
        ("gate refused", "blocked", [], False, 0),
        ("ended", "waiting", [], False, 0),
        ("ended", "waiting", ["acme/follower: health check could not run: ReachMapStale"], True, 0),
        ("ended", "error", [], True, 1),
    ],
)
def test_the_pass_reports_errors_and_health_failures(
    monkeypatch, state_dir, capsys, result, status, health, notify, exit_code
):
    posts = one_unit_pass(monkeypatch, unit_of("acme/follower", "dev"), checks_of(health))
    calls = []

    def revoke(ctx, unit, pending, execute, after_step):
        calls.append(unit.label)
        assert execute is True
        return result, window.Outcome(unit.label, "dev", status)

    monkeypatch.setattr(window, "revoke_pending", revoke)
    assert retirement.run(None)[0] == exit_code
    assert calls == ["acme/follower"] and bool(posts) == notify
    for line in health:
        assert f"• health failed: {line}" in posts[0]
        assert line in capsys.readouterr().out


@pytest.mark.parametrize("unread,paused", [(set(), True), ({"acme/follower"}, False)])
def test_the_pass_pauses_only_on_a_health_check_that_read_unhealthy(monkeypatch, state_dir, unread, paused):
    one_unit_pass(monkeypatch, unit_of("acme/follower", "prod"), checks_of(unread=unread))
    monkeypatch.setattr(
        window,
        "revoke_pending",
        lambda *a: ("revoked", window.Outcome("acme/follower", "prod", "stopped", stop=True)),
    )
    switched = []
    monkeypatch.setattr(window, "set_kill_switch", lambda: switched.append(True))
    assert retirement.run(None)[0] == 1
    assert bool(switched) == paused


@pytest.mark.parametrize(
    "pending, failure",
    [
        ([{"old": {"n": 1}}, {"incomplete": True}], "incomplete"),
        ([{"old": {"n": 1}}, {"old": {"n": 2}}], "error"),
    ],
)
def test_the_pass_touches_no_later_generation_after_a_failure(monkeypatch, pending, failure):
    unit = unit_of("acme/follower", "prod")
    monkeypatch.setattr(window, "kill_switch_stop", lambda fresh=False: None)
    monkeypatch.setattr(state, "pending_propagations", lambda cid: pending)
    monkeypatch.setattr(retirement.runner, "incomplete_message", lambda *a: "incomplete")
    revoked = []

    def revoke(ctx, unit, item, execute, after_step):
        revoked.append(item["old"]["n"])
        return window.ENDED, window.Outcome(unit.label, "prod", "error")

    monkeypatch.setattr(window, "revoke_pending", revoke)
    if failure == "incomplete":
        with pytest.raises(RotationError, match="incomplete"):
            retirement.sweep(None, unit, None)
        assert revoked == []
    else:
        assert [o.status for o in retirement.sweep(None, unit, None)] == ["error"]
        assert revoked == [1]
