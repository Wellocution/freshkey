# Cron on a Linux VM

Runs the window twice a day from cron on a VM you already operate.

## Install

```bash
sudo useradd --system --create-home --home-dir /var/lib/freshkey freshkey
sudo install -d -o freshkey -m 0700 /var/lib/freshkey/state
sudo install -d -o freshkey -m 0750 /var/log/freshkey
gh release download v<version> --repo Wellocution/freshkey --pattern requirements-aws.txt
gh attestation verify requirements-aws.txt --repo Wellocution/freshkey
sudo install -D -m 0644 requirements-aws.txt /opt/freshkey/requirements-aws.txt
sudo UV_PYTHON_INSTALL_DIR=/opt/freshkey/python uv venv --python 3.12 /opt/freshkey/venv
sudo uv pip install --python /opt/freshkey/venv --require-hashes -r /opt/freshkey/requirements-aws.txt
sudo install -m 0755 run-window.sh /opt/freshkey/run-window.sh
sudo install -m 0644 freshkey.cron /etc/cron.d/freshkey
```

The block needs `uv` on the VM; `UV_PYTHON_INSTALL_DIR` keeps a downloaded Python where the `freshkey` user can read it ([installing](../README.md#installing)). Swap `requirements-aws.txt` for the extras you need, such as `requirements-all.txt`. It also runs `gh`, which needs a GitHub login; to keep every credential off the VM, run the two `gh` lines on your own machine and copy the verified file over.

Put `freshkey.yaml`, the registry and the files its `paths` name in `/etc/freshkey/`, readable by `freshkey`. Edit `ROTATION_JOURNAL` in `run-window.sh` to your `journal.shared`.

freshkey itself keeps a second window or retirement pass from starting while one runs (a lock in the state directory). The second line runs the retirement pass hourly; delete it if you do not want one, unless a consumer kind sets `revoke_cleanup` (only the pass runs its `after_revoke`). A window waits up to 45 minutes for a running pass, so its `timeout` is `window.budget_minutes` (the default 60 here) plus that wait plus a margin. Rotate `/var/log/freshkey/window.log` with logrotate, or send it to your log shipper.

## Minimum identity

The VM's own identity (an EC2 instance profile, a GCP service account attached to the VM, or a workload identity), never a long-lived key on disk. It needs:

- read and write on the kill switch and on the one journal object;
- read and write on the secret store locations of the enrolled credentials;
- each enrolled provider's mint, list and revoke permissions.

No person logs in on the VM to run a window.

## Kill switch and journal

Both come from `freshkey.yaml`; see [the overview](../README.md#the-kill-switch). To pause every future window, write `true` to the switch; write `false` to resume.
