# otel (event sink)

Tier: documented (the server suite runs it through the real OpenTelemetry SDK in process, not against a collector). Entry point: `freshkey.sinks` `otel`. Extra: `freshkey[otel]` (opentelemetry-api). Code: `src/freshkey/sinks.py` (`OtelSink`).

Exports each event as an OpenTelemetry span and counter point, and the window's run time as a histogram, through whichever tracer and meter providers the process configured. freshkey installs only the API: configure an SDK and exporter (or auto-instrumentation) in the process, or every call is a no-op.

## Settings

```yaml
event_sink:
  type: otel
```

No other keys. Exporter settings are the SDK's own (for example the standard `OTEL_*` environment variables).

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `trace.get_tracer("freshkey")`, `metrics.get_meter("freshkey")` | | Without an SDK these return no-op objects. | OTR, OTM |
| `tracer.start_span("freshkey <step>", attributes=..., start_time=<ns>).end(end_time=<ns>)` | | Times are integer nanoseconds. | OTR, SDK |
| `create_counter("freshkey.events")`, `.add(1, attributes)` | | Instrument names are valid. | OTM, SPEC |
| `create_histogram("freshkey.window.duration", unit="s")`, `.record(seconds, attributes)` | | Recorded when an event carries `seconds` (the event that closes a window). | OTM |

Counter and histogram attributes: `freshkey.step`, `freshkey.outcome`, `freshkey.mode`, and when present `freshkey.credential` and `freshkey.env`. Spans add `freshkey.reason`, `freshkey.actions` (a list of strings) and `freshkey.fp.<KEY>`, the 8-character fingerprint of each value (ATTR, NAME). The summary text is not exported.

## Minimum permissions

None in freshkey. The exporter needs whatever the collector or backend requires.

## Known limits

- Fingerprints leave the process as span attributes. Treat the tracing backend as you treat the journal (see [../threat-model.md](../threat-model.md)).

## Sources

Read on 2026-11-12.

- OTR: https://opentelemetry-python.readthedocs.io/en/latest/api/trace.html
- OTM: https://opentelemetry-python.readthedocs.io/en/latest/api/metrics.html
- SDK: https://raw.githubusercontent.com/open-telemetry/opentelemetry-python/main/opentelemetry-sdk/src/opentelemetry/sdk/trace/__init__.py
- ATTR: https://raw.githubusercontent.com/open-telemetry/opentelemetry-python/main/opentelemetry-api/src/opentelemetry/attributes/__init__.py
- SPEC: https://opentelemetry.io/docs/specs/otel/metrics/api/
- NAME: https://opentelemetry.io/docs/specs/semconv/general/naming/

Test setup: the SDK's `InMemorySpanExporter` and `InMemoryMetricReader`, or the `otel/opentelemetry-collector` image.
