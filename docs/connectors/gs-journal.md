# gs (journal)

Tier: documented. Entry point: `freshkey.journals` `gs`. Extra: `freshkey[gcp]` (google-auth). Code: `src/freshkey/remote_journal.py` (`GcsJournal`), `src/freshkey/gcs.py`.

One Cloud Storage object holding the journal as JSON lines. An append reads the object and its generation, then uploads with `ifGenerationMatch`, so two machines appending at once cannot lose a record.

## Settings

```bash
export ROTATION_JOURNAL=gs://acme-freshkey/journal.jsonl
```

The journal is chosen by `ROTATION_JOURNAL` (a `gs://bucket/object` URL). Credentials come from Application Default Credentials. There are no config keys of its own. `paths.journal` is joined to the config file's folder as a path, so set a `gs://` journal through `ROTATION_JOURNAL`.

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| Token scope | | `https://www.googleapis.com/auth/devstorage.read_write` reads and changes data, not IAM. | [9] |
| `GET storage/v1/b/{bucket}/o/{object}?alt=media` | body, `x-goog-generation` header | 404 means no journal yet. The JSON API reference does not list the header for media downloads; the official Python client reads it from this same request. | [1], [10], [11], [8] |
| `POST upload/storage/v1/b/{bucket}/o?uploadType=media&name=...&ifGenerationMatch=N` | status | `0` means only if absent. A changed object answers 412. | [2], [4], [3], [8] |

A 412 makes the journal read again and retry, up to 5 attempts. A 429 or 503 is retried the same way with a short exponential backoff, as [8] advises; GCS allows about one write per second to one object name [7]. Without that retry, two appends inside a second could fail the second one.

## Minimum permissions

`roles/storage.objectUser` on the bucket (`storage.objects.get`, `create` and `delete`). Overwriting an object needs `storage.objects.delete` as well as `create` [5], so `roles/storage.objectCreator` is not enough [6].

## Known limits

- Every append rewrites the whole object.
- A download is reused for up to 30 seconds by readers; an append always reads fresh.
- No official emulator exists. `fsouza/fake-gcs-server` v1.56.1 honors `ifGenerationMatch` on a media upload, `0` included, answering 412, and sets `X-Goog-Generation` on an `alt=media` download [12]. It is not in the server suite.

## Sources

1. Google Cloud, [Objects: get](https://docs.cloud.google.com/storage/docs/json_api/v1/objects/get) (media download), read 2026-11-12.
2. Google Cloud, [Objects: insert](https://docs.cloud.google.com/storage/docs/json_api/v1/objects/insert) (media upload parameters), read 2026-11-12.
3. Google Cloud, [Request preconditions](https://docs.cloud.google.com/storage/docs/request-preconditions) (`ifGenerationMatch`, `0`, 412), read 2026-11-12.
4. Google Cloud, [Upload objects from a file system](https://docs.cloud.google.com/storage/docs/uploading-objects) (simple upload), read 2026-11-12.
5. Google Cloud, [IAM permissions for Cloud Storage](https://docs.cloud.google.com/storage/docs/access-control/iam-permissions) (an overwrite needs `delete`), read 2026-11-12.
6. Google Cloud, [IAM roles for Cloud Storage](https://docs.cloud.google.com/storage/docs/access-control/iam-roles) (`objectUser` and `objectCreator`), read 2026-11-12.
7. Google Cloud, [Quotas & limits](https://docs.cloud.google.com/storage/quotas) (one write per second per object name), read 2026-11-12.
8. Google Cloud, [HTTP status and error codes for JSON](https://docs.cloud.google.com/storage/docs/json_api/v1/status-codes) (412, and retry advice for 429 and 503), read 2026-11-12.
9. Google Cloud, [Cloud Storage OAuth 2.0 scopes](https://docs.cloud.google.com/storage/docs/oauth-scopes) (`devstorage.read_write`), read 2026-11-12.
10. Google, [python-storage blob.py](https://raw.githubusercontent.com/googleapis/python-storage/main/google/cloud/storage/blob.py) (generation read from the download response), read 2026-11-12.
11. Google Cloud, [HTTP headers and query string parameters for XML API](https://docs.cloud.google.com/storage/docs/xml-api/reference-headers) (`x-goog-generation`), read 2026-11-12.
12. fsouza, [fake-gcs-server v1.56.1 source](https://github.com/fsouza/fake-gcs-server/tree/v1.56.1) (simple upload preconditions, 412 mapping, `X-Goog-Generation` on download), read 2026-11-13.
