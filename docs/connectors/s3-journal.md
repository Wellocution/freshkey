# s3 (journal)

Tier: emulated (library CI runs it against a moto, `tests/servers.sh`). Entry point: `freshkey.journals` `s3`. Extra: none; the `aws` CLI must be on PATH. Code: `src/freshkey/journal.py` (`S3Journal`).

The journal as JSON lines in S3 segments: the object the URL names is segment 0, and later segments are `<key>.000001`, `<key>.000002` and on. An append reads the last segment and writes it back with a conditional write, so two machines appending at once cannot lose a record. Past 1 MB the next append starts the next segment instead, created only if absent, so a write moves at most about 1 MB however long the journal grows. A read lists the segments and downloads only those whose ETag the local cache (`<state_dir>/journal-segments`) does not hold; records come back in segment order, and freshkey's state sorts them by time.

Segment 0 may hold a journal written before segments existed. Only a runner (`FRESHKEY_HEADLESS=1`) moves past it, and it first appends a line that is not JSON (the seal). A reader that does not know segments then fails every read of the journal instead of acting on part of it. A record another machine appended after the seal is still read.

## Settings

The journal is chosen by the environment variable `ROTATION_JOURNAL`, else `paths.journal`. The URL scheme picks the plugin. The region comes from the config:

```yaml
journal:
  shared: s3://acme-freshkey/journal.jsonl
  region: us-east-1
  state_dir: ~/.freshkey/state
```

```bash
export ROTATION_JOURNAL=s3://acme-freshkey/journal.jsonl
```

| Key | Required | Meaning |
| --- | --- | --- |
| `journal.shared` | no | A journal another machine writes, read as well when `ROTATION_JOURNAL` is unset. |
| `journal.region` | yes, for an `s3://` journal | The bucket's region. |

`paths.journal` is joined to the config file's folder as a path, so set an `s3://` journal through `ROTATION_JOURNAL`.

## API calls

The CLI runs with the ambient AWS login (profile, SSO or instance role).

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `aws s3api list-objects-v2 --bucket B --prefix K --region R --output json` | `Contents[].Key`, `Contents[].ETag` | Lists segment 0 and every `K.NNNNNN` in one call; no `Contents` means no journal yet. The CLI follows continuation tokens itself. Any failure stops the read. | LOV2, CLIL |
| `aws s3api get-object --bucket B --key K --region R <outfile>` | `ETag` on stdout | Downloads a listed segment the cache does not hold under that ETag. | CLIG, GO |
| `aws s3api put-object ... --if-match <ETag>` | `ETag` on stdout | Appends to the last segment. A changed object answers 412 `PreconditionFailed`; a race answers 409 `ConditionalRequestConflict`. Both list again and retry, up to 5 attempts. | PO, CLIP |
| `aws s3api put-object ... --if-none-match '*'` | `ETag` on stdout | Creates the next segment only when absent; a second writer creating it at the same time gets 412 and appends to it instead. | PO, CW |

Checked against real S3, the quoted ETag from `get-object` is accepted by `--if-match`.

## Minimum permissions

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
     "Resource": "arn:aws:s3:::acme-freshkey/journal.jsonl*"},
    {"Effect": "Allow", "Action": "s3:ListBucket",
     "Resource": "arn:aws:s3:::acme-freshkey"}
  ]
}
```

## Known limits

- Every append rewrites the last segment, at most about 1 MB.
- A listing is reused for up to 30 seconds by readers; an append always lists fresh.
- The first read on a new machine downloads every segment, segment 0 whole however large it is.
- moto and LocalStack do not document conditional-write support, so the 412 and 409 paths are proven only against real S3.

## Sources

Read on 2026-11-12; CLIL on 2026-11-16.

- CW: https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html
- LOV2: https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html
- CLIL: https://docs.aws.amazon.com/cli/latest/reference/s3api/list-objects-v2.html
- PO: https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html
- GO: https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html
- CLIP: https://docs.aws.amazon.com/cli/latest/reference/s3api/put-object.html
- CLIG: https://docs.aws.amazon.com/cli/latest/reference/s3api/get-object.html
- CLIRC: https://docs.aws.amazon.com/cli/latest/userguide/cli-usage-returncodes.html
- S3ACT: https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-actions.html
