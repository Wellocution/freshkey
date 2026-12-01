# SPDX-License-Identifier: FSL-1.1-ALv2
"""Value-free journal records of minted credentials, so the next run gives back what a killed run minted but never
propagated. A provider whose create is ambiguous (the vendor may create without answering) journals its intent before
the create; the runner journals every other minted handle right after the mint."""

from uuid import uuid4

from .. import ambient, state

INTENT = "mint-intent"
CLEANED = "mint-cleaned"
# Create statuses after which the vendor holds nothing, so the intent is settled at once.
NOTHING_CREATED = (400, 401, 403, 404, 405, 422, 429)
INTENTS = {
    INTENT,
    "named-mint-intent",
    "modal-mint-intent",
    "observability-mint-intent",
    "openai-mint-intent",
}
CLEANERS = {
    CLEANED,
    "named-mint-cleaned",
    "modal-mint-cleaned",
    "observability-mint-cleaned",
    "openai-mint-cleaned",
}
PROPAGATES = {"propagate-started", "propagate"}


def handle_of(minted) -> dict:
    """The handle as the propagate journals it, with the new values' fingerprints that make it unique."""
    return {
        **minted.handle,
        "fps": {name: value.fp for name, value in minted.values.items()},
    }


def record(provider, action, handle):
    state.append(
        {
            "credential": provider.credential.id,
            "module": provider.credential.module,
            "mode": "execute",
            "action": action,
            "new": handle,
        }
    )


def start(provider, **handle):
    handle = {"mint_id": provider.resource_prefix + uuid4().hex, **handle}
    record(provider, INTENT, handle)
    return handle


def covers(new: dict, handle: dict) -> bool:
    return all(new.get(key) == value for key, value in handle.items())


def pending(provider) -> list[dict]:
    """Intent handles no open or finished propagate took up and no cleanup gave back. An abandoned propagate, finished
    or not, hands its intent back to cleanup unless the abandon recorded `mint-cleaned`. A later propagate of another
    mint under the same handle (only the provider's `reused_handle_keys` when it declares them) supersedes the intent:
    a reusable handle (a Heroku credential name) now names the credential consumers run on."""
    records = [
        r
        for r in state.read_all()
        if r.get("credential") == provider.credential.id and r.get("mode") == "execute"
    ]
    abandoned = {
        r.get("propagation_ts")
        for r in records
        if r.get("action") == "propagate-abandoned"
    }
    abandoned |= {
        r.get("started_ts")
        for r in records
        if r.get("action") == "propagate" and r.get("ts") in abandoned
    }
    taken = [
        r.get("new") or {}
        for r in records
        if r.get("action") in CLEANERS
        or (r.get("action") in PROPAGATES and r.get("ts") not in abandoned)
    ]
    propagated = [r for r in records if r.get("action") in PROPAGATES]
    return [
        r["new"]
        for r in records
        if r.get("action") in INTENTS
        and r.get("module") == provider.credential.module
        and not any(covers(new, r["new"]) for new in taken)
        and not any(_superseded(provider, r, later) for later in propagated)
    ]


def _superseded(provider, intent: dict, later: dict) -> bool:
    keys = provider.reused_handle_keys or set(intent["new"]) - {"fps"}
    handle = {k: v for k, v in intent["new"].items() if k in keys}
    new = later.get("new") or {}
    return (
        later.get("ts", "") > intent.get("ts", "")
        and covers(new, handle)
        and new.get("fps") != intent["new"].get("fps")
    )


def given_back(provider, handle: dict) -> bool:
    return any(
        r.get("action") in CLEANERS
        and r.get("credential") == provider.credential.id
        and r.get("mode") == "execute"
        and covers(r.get("new") or {}, handle)
        for r in state.read_all()
    )


def journal(provider, minted) -> None:
    """Journals the minted handle unless a pending intent already holds every field of it, so the ids the create
    returned are durable before verify."""
    handle = handle_of(minted)
    if not any(covers(intent, handle) for intent in pending(provider)):
        record(provider, INTENT, handle)


def cleaned(provider, minted) -> None:
    record(provider, CLEANED, handle_of(minted))


def settle_failed(provider, handle, error, served) -> None:
    """After a create that failed, gives back what it made now instead of at the next run's reconcile."""
    try:
        if provider.abandon_intent(handle, served):
            record(provider, CLEANED, handle)
    except Exception as cleanup:
        error.add_note(
            f"giving back the failed mint failed ({ambient.describe(cleanup)}); the next run retries"
        )


def reconcile(provider, served) -> list[str]:
    """Gives back every unadopted mint before the next one; `served` is what the store serves now, which no give-back
    may touch. An intent the provider cannot settle yet, refuses, or whose give-back fails, stays for a later run; the
    provider's own preflight refuses the mint if the leftover blocks it."""
    notes = []
    for handle in pending(provider):
        try:
            settled = provider.abandon_intent(handle, served)
            if settled:
                record(provider, CLEANED, handle)
        except Exception as error:
            notes.append(
                f"could not give back an unpropagated mint ({describe(handle)}): {ambient.describe(error)}"
            )
            continue
        notes.append(
            f"{'gave back' if settled else 'kept, not visible yet,'} an unpropagated mint ({describe(handle)})"
        )
    return notes


def describe(handle: dict) -> str:
    return ", ".join(
        f"{key} {value}"
        for key, value in sorted(handle.items())
        if isinstance(value, str) and key != "fps"
    )
