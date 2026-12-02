# Writing a consumer (pickup)

A consumer is one kind of deployment that must pick up a new value: a restart, a redeploy, a CI secret, a reload request. Read [README.md](README.md) first, and write the research record before the code.

Entry-point group: `freshkey.consumers`. Contract kit: `freshkey.testing.ConsumerContract`. Reference implementation: `src/freshkey/consumers/webhook.py` (about 120 lines).

## Where it appears

A registry entry lists pickups under a consumer. The `kind` is your entry-point name; the other fields are the target your consumer reads.

```yaml
consumers:
  - kind: plain
    name: billing service
    pickup: restart
    pickups:
      - kind: acme-reload
        sources: ["prod:/billing:ACME_API_TOKEN"]
        service: billing
```

`sources` are the store locations the pickup delivers. freshkey reads them from the store and hands your consumer their values.

## The protocol

Subclass `freshkey.interfaces.Consumer` for its defaults, and register an instance:

```python
from freshkey.interfaces import Consumer, Observed
from freshkey.permissions import Permissions
from freshkey.secret import RotationError


class AcmeReload(Consumer):
    required = ("service",)

    def validate(self, target):
        if not target["service"].isidentifier():
            raise RotationError("acme-reload service must be a plain name")

    def resources(self, target):
        return {("acme-reload", target["service"])}

    def permissions(self, target):
        return Permissions()

    def deliver(self, ctx, credential, target, values, guard):
        ...
        return {"reloaded_at": ctx.now().isoformat()}

    def verify(self, target, since, receipt, store, signals, drain):
        ...
        return Observed()


ACME_RELOAD = AcmeReload()
```

```toml
[project.entry-points."freshkey.consumers"]
acme-reload = "acme_freshkey.reload:ACME_RELOAD"
```

| Member | Contract |
| --- | --- |
| `required` | Target fields that must be present as non-empty strings. Before `validate`, freshkey checks them, and checks that `sources` is a non-empty list of locations in known environments. |
| `validate(target)` | Raise `RotationError` for a target this kind cannot deploy. Runs in `freshkey check`, so keep it offline. |
| `resources(target)` | A set of tuples naming everything the pickup deploys to or reads the deploy state of (a service, an app, a workload), named the same way by every kind that touches it. Two pickups that share any resource never run at once. Must be stable for equal targets. |
| `permissions(target)` | A `freshkey.permissions.Permissions` of what the runner needs beyond reading the sources (for example a store location holding a deploy token, in `reads`). |
| `deliver(ctx, credential, target, values, guard)` | Deploy `values` (source string to `Secret`) and return the receipt, a JSON-safe dict with no value in it. Call `guard()` while you wait; it raises once the window must stop. |
| `verify(target, since, receipt, store, signals, drain)` | Look at the live deployment and return `Observed()`. Set `Observed(pending="why")` while it does not yet run the values written at `since`, and `Observed(draining="why")` while old instances still serve. |
| `receipt_holds(ctx, target, receipt, since)` | Whether a journaled receipt still stands, so a later run does not deploy again. Default `True`. It runs with `memory_mb - deliver_memory_mb` admitted, when that is above 0. |
| `before_revoke(ctx, target, old)` | Raise while the target still uses a credential a `revoke_cleanup` provider is retiring. |
| `after_revoke(ctx, target, old)` | Remove the copy of `old` a `revoke_cleanup` provider's revoke left at the target. The retirement pass calls it once per revoke and target, and again the next hour while it raises; the window's own revokes never call it, so a `revoke_cleanup` kind needs the pass scheduled. |
| `duration_class(target)` | The name of the pickup's duration: a row of `freshkey.step_time.PICKUP_MINUTES` or of the installation's `window.pickup_minutes`, or None. |
| `expected_minutes(target)` | The pickup's typical (p90) minutes, which decide whether a write fits before the window stops. Default: the row `duration_class` names (an unknown name raises `RotationError`), or 10 minutes when it is None. A pickup that is an API call of seconds overrides it to return 0. |

Attributes with defaults: `may_clear_previous` (True), `rechecks_sources` (True: after `deliver`, freshkey reads the sources again and refuses a change), `shares_runs` and `merges_own_targets` with `merge_key`, `merged` and `delivers` (several credentials whose targets share a `merge_key` get one deploy), `drain` (how long old instances keep serving), `revoke_cleanup`, `old_instances_serve` (False: old instances keep taking requests after `deliver` returns, with no signal of when they stop, so a `dual_key` step that writes one of the target's sources keeps the soak before the next step for every signal-less store reader; True for `modal-redeploy`).

`deploys_in_deliver` (False) buys concurrency across the window's lanes. Set it only when `deliver` returns after the deploy took (the rollout finished, the new revision serves, the service confirmed the values), not when it only starts one, and when `verify` still passes after a later deploy of the same resources that carries the current values. Then a dev or staging pickup sharing a resource with a production one runs beside the production lane: each `deliver` (with its receipt) and each `verify` read holds its resources, so none overlaps another deploy of them, and a production pickup waits for at most one running dev or staging deliver. Left False, a dev or staging unit sharing a resource with a production unit waits for the whole production lane.

`memory_mb` (512) is the most one pickup of the kind adds to the host's memory use, its child processes included. The window runs pickups from every lane side by side while their estimates fit in what the host can still give less `window.memory_reserve_mb`, and always at least one. Measure the CLI the kind runs (its peak resident memory over the whole process tree) and leave headroom: an estimate too low risks running the host out of memory, one too high only runs fewer at once. A kind that only makes HTTP calls from the runner's own process needs little; the built-in HTTP kinds use 64. `deliver_memory_mb` (None, meaning `memory_mb`) is what `deliver` alone adds, for a kind whose CLI runs only in `receipt_holds`: `modal-redeploy` delivers by HTTP calls (0) and charges its 192 to the receipt re-check. A delivery charged 0 always fits.

The `verify` argument the base class names `infisical` is the installation's store, whatever its type.

### Rules

- The receipt and every error must hold no value. To prove which value a deployment runs, compare fingerprints, not values.
- `verify` must report `pending` until it has evidence. A deploy that started before `since` proves nothing.
- If your platform cannot show which value is live, say so in the research record. freshkey then leans on the soak.
- `verify` runs on every cutover read, so it reads the live deployment each time and keeps nothing between calls. What freshkey itself reads fresh and reuses is in [concepts.md](../concepts.md#cutover).

### Running in parallel

The window runs two pickups at once only when their `resources()` share nothing, so name exactly what each one deploys to or restarts, and nothing it only reads: one tuple per service, app or workload, keyed by everything that tells two apart (`(kind, environment, service)`), never one tuple for the whole platform. A kind that raises or returns nothing makes its entry run alone, its pickups fail until `resources()` names what they deploy, and `freshkey doctor` warns about it. Two credentials deploying one resource separately take turns; to let them share one deploy, set `shares_runs` and give their targets one `merge_key`, with `merged` building the shared target. `freshkey window --lanes` shows the effect on an installation.

## The contract kit

```python
import pytest
from freshkey.testing import ConsumerContract


class TestAcmeReload(ConsumerContract):
    @pytest.fixture
    def consumer(self):
        return ACME_RELOAD

    @pytest.fixture
    def target(self): ...

    @pytest.fixture
    def invalid_target(self): ...

    @pytest.fixture
    def pickup_ctx(self): ...

    @pytest.fixture
    def credential(self): ...

    @pytest.fixture
    def drift(self): ...
```

- `target`: a valid target whose `sources` the store serves.
- `invalid_target`: a target `validate` must refuse.
- `pickup_ctx`: a `freshkey.runner.Context` over a store serving the sources, with any journal state the kind needs.
- `credential`: the registry entry the target belongs to.
- `drift`: `() -> None`, changing the live deployment outside freshkey.

It proves: `validate` accepts the target and refuses the invalid one; `resources` is non-empty and stable; a delivery is seen live and its receipt holds; after drift the target is pending and the receipt no longer holds; no value appears in the receipt.

## Known gaps in this release

- The end-to-end test for a new consumer is the kit above plus a run against your platform's emulator. There is no separate harness yet.

## Research record

Write `docs/connectors/<kind>.md` before the code: the deploy or reload call, how the platform reports which revision or value is live and since when, how long old instances keep serving, and the least permissions. See [README.md](README.md).
