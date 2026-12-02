# EC2 runner

A small dedicated instance runs the window from a systemd timer under its instance profile. People reach it only through SSM Session Manager.

## The instance

- A small Linux instance in a private subnet with outbound access (a NAT gateway, or VPC endpoints for every AWS service it calls plus a route to each vendor), no inbound security group rules and no SSH key pair.
- IMDSv2 required (`HttpTokens=required`, hop limit 1).
- An instance profile whose role has `AmazonSSMManagedInstanceCore` for Session Manager, plus [`instance-role-policy.json`](instance-role-policy.json) with its placeholders filled in.
- An encrypted root volume. Nothing else runs on it.
- Size: 2 GB of memory runs pickups about one at a time; more lets redeploys run side by side ([sizing the runner](../../README.md#sizing-the-runner)).

## Install

```bash
sudo useradd --system --create-home --home-dir /var/lib/freshkey --shell /usr/sbin/nologin freshkey
gh release download v<version> --repo Wellocution/freshkey --pattern requirements-aws.txt
gh attestation verify requirements-aws.txt --repo Wellocution/freshkey
sudo install -D -m 0644 requirements-aws.txt /opt/freshkey/requirements-aws.txt
sudo UV_PYTHON_INSTALL_DIR=/opt/freshkey/python uv venv --python 3.12 /opt/freshkey/venv
sudo uv pip install --python /opt/freshkey/venv --require-hashes -r /opt/freshkey/requirements-aws.txt
sudo install -d -m 0755 /etc/freshkey
sudo install -m 0644 runner.env /etc/freshkey/runner.env
sudo install -m 0644 freshkey-window.service freshkey-window.timer freshkey-retire.service freshkey-retire.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now freshkey-window.timer freshkey-retire.timer
```

The block needs `uv` on the instance; `UV_PYTHON_INSTALL_DIR` keeps a downloaded Python where the service can read it ([installing](../README.md#installing)). Swap `requirements-aws.txt` for the extras you need, such as `requirements-all.txt`. It also runs `gh`, which needs a GitHub login; to keep every credential off the instance, run the two `gh` lines on your own machine and copy the verified file over.

Put `freshkey.yaml`, the registry and the files its `paths` name in `/etc/freshkey/`, and fill in the placeholders in `runner.env`. The AWS CLI must be on the `PATH`: the `aws-ssm-parameter` switch and the `s3://` journal call it. With the Infisical store, also install the `infisical` CLI and set `INFISICAL_ROTATOR_IDENTITY_ID` in `runner.env` ([deploy/README.md](../README.md#what-every-runner-sets)).

The unit is a oneshot, so a timer never starts a second window while one runs. `freshkey-retire.timer` runs the retirement pass at 20 past every hour, which revokes a rotation soon after its soak ends instead of at the next window; leave it disabled if you do not want it, unless a consumer kind sets `revoke_cleanup` (only the pass runs its `after_revoke`). A window waits up to 45 minutes for a running pass, so `TimeoutStartSec` (110 minutes) is `window.budget_minutes` plus that wait plus a margin. `journalctl -u freshkey-window -u freshkey-retire` shows each run; ship it to your logs.

## Minimum identity

The instance profile, and nothing on disk. [`instance-role-policy.json`](instance-role-policy.json) is the floor:

- `KillSwitch`: read and write on the one SSM parameter;
- `Journal`: get and put on the journal's segments, the object and every `journal.jsonl.NNNNNN` beside it (appends are conditional puts);
- `JournalSegments`: list under that key, which is how a read finds the segments;
- `SecretStore`: the four AWS Secrets Manager calls the `aws-secrets-manager` store makes, on your secret prefix. Remove it for any other store: on Infisical the runner reaches the store through its machine identity, not this role;
- `RotateAccessKeys`: an example provider grant, for `aws_iam_access_key` entries; add one statement per enrolled provider and remove what you do not enroll.

## Kill switch and journal

```yaml
kill_switch:
  type: aws-ssm-parameter
  name: /freshkey/paused
  region: <region>
journal:
  shared: s3://<journal-bucket>/journal.jsonl
  region: <region>
  state_dir: /var/lib/freshkey/state
```

Create the parameter holding `false` before the first window. To pause, set it to `true` (`aws ssm put-parameter --name /freshkey/paused --value true --overwrite`); the window also sets it when it stops on a failure. Turn on bucket versioning for the journal bucket and deny `s3:DeleteObject` on the journal object to everyone.
