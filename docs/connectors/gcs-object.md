# gcs-object (kill switch)

Tier: documented. Entry point: `freshkey.kill_switches` `gcs-object`. Extra: `freshkey[gcp]` (google-auth). Code: `src/freshkey/kill_switches.py` (`GcsObjectKillSwitch`), `src/freshkey/gcs.py`.

A kill switch held in one Cloud Storage object. Only the text `false` (any case, surrounding whitespace ignored) lets a window run. Any other text, a missing object or a failed read stops it.

## Settings

```yaml
kill_switch:
  type: gcs-object
  uri: gs://acme-freshkey/paused
```

| Key | Required | Meaning |
| --- | --- | --- |
| `uri` | yes | `gs://bucket/object`. |

Credentials come from Application Default Credentials. Create the object holding `false` before the first window.

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `GET storage/v1/b/{bucket}/o/{object}?alt=media` | body | 404 is unreadable, so the window stops. | GOBJ, GSC |
| `POST upload/storage/v1/b/{bucket}/o?uploadType=media&name=...` | status | Writes `true` with no precondition. | GUP, GSC |

## Minimum permissions

`roles/storage.objectUser` on the bucket. Overwriting needs `storage.objects.delete` as well as `create` (GPERM), so `roles/storage.objectCreator` cannot pause. A reader that only checks the switch needs `roles/storage.objectViewer`.

## Known limits

- freshkey writes `true` to pause and never clears the switch. A person writes `false` to resume.
- No official emulator exists.

## Sources

Read on 2026-11-12.

- GOBJ: https://docs.cloud.google.com/storage/docs/json_api/v1/objects/get
- GUP: https://docs.cloud.google.com/storage/docs/uploading-objects
- GPERM: https://docs.cloud.google.com/storage/docs/access-control/iam-permissions
- GROLE: https://docs.cloud.google.com/storage/docs/access-control/iam-roles
- GSC: https://docs.cloud.google.com/storage/docs/json_api/v1/status-codes
