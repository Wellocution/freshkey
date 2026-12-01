# SPDX-License-Identifier: FSL-1.1-ALv2
"""The invariants every `SecretStore` keeps, as plain checks: `testing.StoreContract` runs them under pytest against a
plugin's test store, and `freshkey selftest` runs them live against a throwaway secret in a configured store. A check
raises `ContractFailure` naming what broke (never a value), or `Skipped` when it does not apply to the store."""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

from .gate import PriorVersion, select_prior_version
from .model import Location, Unversioned
from .secret import RotationError, Secret
from .store import capabilities_at

CONTRACT_VALUE = "contract-value-7f3c9a"


class ContractFailure(AssertionError):
    pass


class Skipped(Exception):
    pass


@dataclass
class Subject:
    """What the checks run on. `pair` is two locations (A, B) in one native secret and `other` a location in another
    native secret of the same environment, each already holding a value; `outside_write(location, value)` writes as
    another client would; `unsupported_layout` is groups the store cannot write together; `refuses_concurrent_change`
    says whether a write planned before another client changed the same native secret is refused (a store with a
    write precondition) or lands only its own keys."""

    store: object
    pair: tuple[Location, Location]
    other: Location
    outside_write: Callable[[Location, str], None]
    unsupported_layout: list[dict[Location, Secret]]
    refuses_concurrent_change: bool


def require(condition: bool, what: str) -> None:
    if not condition:
        raise ContractFailure(what)


@contextmanager
def raises(kind: type[BaseException], what: str, match: str | None = None):
    try:
        yield
    except kind as error:
        if match is not None and match not in str(error):
            raise ContractFailure(f"{what}: raised without {match!r}") from None
        return
    raise ContractFailure(f"{what}: did not raise {kind.__name__}")


def written(store, values: dict[Location, Secret]) -> None:
    for batch in store.write_batches([values]):
        store.write(batch)


def a_write_reads_back_and_leaves_its_sibling(s: Subject) -> None:
    a, b = s.pair
    sibling = s.store.get_secret(b).value.fp
    written(s.store, {a: Secret("v1")})
    require(s.store.get_secret(a).value.reveal() == "v1", "a written value reads back")
    require(s.store.get_secret(b).value.fp == sibling, "a write leaves its sibling key unchanged")


def secret_id_holds_and_history_matches_the_capability(s: Subject) -> None:
    a, _ = s.pair
    first = s.store.get_secret(a)
    written(s.store, {a: Secret("v1")})
    second = s.store.get_secret(a)
    require(second.secret_id == first.secret_id, "the secret id holds across a write")
    if not capabilities_at(s.store, a).versioned:
        with raises(Unversioned, "an unversioned store refuses a version read"):
            s.store.get_version(a, first.version)
        return
    require(second.version > first.version, "a write makes a later version")
    require(s.store.get_version(a, first.version).value.fp == first.value.fp, "the prior version reads back")
    listed = {v.version: v.value.fp for v in s.store.list_versions(first.secret_id)}
    require(listed.get(first.version) == first.value.fp, "the history lists the prior version")
    require(listed.get(second.version) == second.value.fp, "the history lists the new version")


def a_pin_selects_the_prior_version_and_refuses_it_served_again(s: Subject) -> None:
    a, _ = s.pair
    if not capabilities_at(s.store, a).versioned:
        raise Skipped("unversioned: pins hold a fingerprint only")
    prior = s.store.get_secret(a)
    pin = PriorVersion.from_record(prior, "")
    written(s.store, {a: Secret("v1")})
    chosen = select_prior_version(pin, [s.store.get_version(a, prior.version)], s.store.get_secret(a))
    require(chosen.value.fp == prior.value.fp, "a pin selects the prior version")
    written(s.store, {a: prior.value})
    with raises(RotationError, "a pin refuses the old value served again", "serves the old value again"):
        select_prior_version(pin, [s.store.get_version(a, prior.version)], s.store.get_secret(a))


def one_native_secret_is_one_batch_and_each_location_one_write(s: Subject) -> None:
    a, b = s.pair
    require(len(s.store.write_batches([{a: Secret("x"), b: Secret("y")}])) == 1, "one native secret is one batch")
    batches = s.store.write_batches([{a: Secret("x")}, {s.other: Secret("y")}])
    require(
        sorted(loc for batch in batches for loc in batch.locations) == sorted([a, s.other]),
        "each location is written once",
    )


def a_concurrent_change_is_never_lost(s: Subject) -> None:
    a, b = s.pair
    before = s.store.get_secret(a).value.fp
    [batch] = s.store.write_batches([{a: Secret("mine")}])
    s.outside_write(b, "theirs")
    if s.refuses_concurrent_change:
        try:
            s.store.write(batch)
        except RotationError as refused:
            require("mine" not in str(refused), "a refused write names no value")
        else:
            raise ContractFailure("a write planned before another client's change is refused")
        require(s.store.get_secret(a).value.fp == before, "a refused write leaves the value")
    else:
        s.store.write(batch)
        require(s.store.get_secret(a).value.reveal() == "mine", "a write lands over another client's change")
    require(s.store.get_secret(b).value.reveal() == "theirs", "another client's change is kept")


def references_resolve_only_where_supported(s: Subject) -> None:
    a, b = s.pair
    spelled = Secret("${" + b.key + "}")
    if capabilities_at(s.store, a).references:
        require(s.store.reference_target(a, spelled) is not None, "a reference resolves")
        return
    require(s.store.reference_target(a, spelled) is None, "a store without references reads none")
    require(s.store.references_in(a, spelled) == [], "a store without references finds none")
    written(s.store, {a: spelled})
    require(s.store.get_secret(a).value.reveal() == spelled.reveal(), "reference syntax is stored as text")


def an_unsupported_layout_is_refused(s: Subject) -> None:
    a, _ = s.pair
    with raises(RotationError, "a layout the store cannot write is refused"):
        s.store.write_batches(s.unsupported_layout)
    with raises(RotationError, "one location in two groups is refused"):
        s.store.write_batches([{a: Secret("x")}, {a: Secret("y")}])


def an_empty_value_reads_back_empty(s: Subject) -> None:
    a, _ = s.pair
    written(s.store, {a: Secret("")})
    require(s.store.get_secret(a).value.reveal() == "", "an empty value reads back empty")


def values_stay_out_of_every_text(s: Subject) -> None:
    a, _ = s.pair
    value = Secret(CONTRACT_VALUE)
    [batch] = s.store.write_batches([{a: value}])
    s.store.write(batch)
    record = s.store.get_secret(a)
    texts = [repr(batch), str(batch), repr(record), str(record)]
    try:
        s.store.get_secret(a.with_key("CONTRACT_MISSING_KEY"))
    except RotationError as missing:
        texts.append(str(missing))
        require("CONTRACT_MISSING_KEY" in str(missing), "a missing key's error names the key")
    else:
        raise ContractFailure("reading a missing key raises")
    require(not [text for text in texts if CONTRACT_VALUE in text], "no batch, record or error text holds a value")


CHECKS = (
    a_write_reads_back_and_leaves_its_sibling,
    secret_id_holds_and_history_matches_the_capability,
    a_pin_selects_the_prior_version_and_refuses_it_served_again,
    one_native_secret_is_one_batch_and_each_location_one_write,
    a_concurrent_change_is_never_lost,
    references_resolve_only_where_supported,
    an_unsupported_layout_is_refused,
    an_empty_value_reads_back_empty,
    values_stay_out_of_every_text,
)
