# SPDX-License-Identifier: FSL-1.1-ALv2
"""Event sinks beyond Slack (`freshkey.sinks`): a JSON webhook, JSON lines on stdout for any log shipper, and
OpenTelemetry spans and metrics (`freshkey[otel]`)."""

import json
import sys
from dataclasses import dataclass
from time import time_ns

import httpx

from .events import RotationEvent
from .interfaces import SecretStore
from .model import Location
from .secret import RotationError, require_https


@dataclass
class WebhookSink:
    """POSTs each event and summary as JSON to a URL the store holds, since a webhook URL is often its own credential."""

    store: SecretStore
    url: Location

    def _post(self, document: dict) -> None:
        url = self.store.get_secret(self.url).value
        require_https(url.reveal(), f"event webhook {self.url}")
        try:
            response = httpx.post(url.reveal(), json=document, timeout=30)
        except httpx.HTTPError as error:
            raise RotationError(f"event webhook {self.url} unreachable: {type(error).__name__}") from None
        if not response.is_success:
            raise RotationError(f"event webhook {self.url} returned {response.status_code}")

    def event(self, event: RotationEvent) -> None:
        self._post({"type": "event", **event.fields()})

    def summary(self, text: str) -> None:
        self._post({"type": "summary", "text": text})


class StdoutJsonSink:
    """One JSON object per line on stdout (stderr under `--json`, which keeps stdout for its one document)."""

    def _line(self, document: dict) -> None:
        print(json.dumps(document, sort_keys=True), file=sys.stdout, flush=True)

    def event(self, event: RotationEvent) -> None:
        self._line({"type": "event", **event.fields()})

    def summary(self, text: str) -> None:
        self._line({"type": "summary", "text": text})


class OtelSink:
    """A span per event, a `freshkey.events` counter by step and outcome, and the window's run time as the
    `freshkey.window.duration` histogram. The summary is prose for people, so it is not exported."""

    def __init__(self, tracer, meter):
        self._tracer = tracer
        self._events = meter.create_counter("freshkey.events", description="Rotation outcomes by step")
        self._duration = meter.create_histogram(
            "freshkey.window.duration", unit="s", description="Rotation window run time"
        )

    def event(self, event: RotationEvent) -> None:
        attributes = {
            "freshkey.step": event.step,
            "freshkey.outcome": event.outcome,
            "freshkey.mode": event.mode,
            **({"freshkey.credential": event.credential} if event.credential else {}),
            **({"freshkey.env": event.env} if event.env else {}),
        }
        span_attributes = {
            **attributes,
            **({"freshkey.reason": event.reason} if event.reason else {}),
            **({"freshkey.actions": list(event.actions)} if event.actions else {}),
            **{f"freshkey.fp.{name}": fp for name, fp in event.fingerprints.items()},
        }
        ended = time_ns()
        started = ended - int(event.seconds * 1e9) if event.seconds is not None else ended
        self._tracer.start_span(
            f"freshkey {event.step}", attributes=span_attributes, start_time=started
        ).end(end_time=ended)
        self._events.add(1, attributes)
        if event.seconds is not None:
            self._duration.record(event.seconds, {"freshkey.outcome": event.outcome, "freshkey.mode": event.mode})

    def summary(self, text: str) -> None:
        return None


def webhook(store: SecretStore, config: dict) -> WebhookSink:
    """`url`: the store location holding the webhook URL."""
    return WebhookSink(store, Location.parse(config["url"]))


def stdout_json(store: SecretStore, config: dict) -> StdoutJsonSink:
    return StdoutJsonSink()


def otel(store: SecretStore, config: dict) -> OtelSink:
    """Exports through whichever tracer and meter providers the process configured (an SDK or auto-instrumentation)."""
    from opentelemetry import metrics, trace

    return OtelSink(trace.get_tracer("freshkey"), metrics.get_meter("freshkey"))
