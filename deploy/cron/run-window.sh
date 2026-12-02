#!/bin/sh
set -eu
export FRESHKEY_HEADLESS=1
export FRESHKEY_CONFIG=/etc/freshkey/freshkey.yaml
export ROTATION_JOURNAL=s3://acme-freshkey-journal/journal.jsonl
export ROTATION_STATE_DIR=/var/lib/freshkey/state
umask 077
exec /opt/freshkey/venv/bin/freshkey window "$@" --execute
