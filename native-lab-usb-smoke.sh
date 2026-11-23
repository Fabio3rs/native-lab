#!/bin/bash
# Explicit hardware opt-in; enumerate/open/read descriptors only.
set -euo pipefail
umask 077
ROOT=$(dirname -- "$(realpath -- "$0")")
if [[ "${1:-}" != --require-hardware ]]; then
    printf 'SKIP: USB hardware test requires --require-hardware VID PID [PORT]\n'
    exit 77
fi
[[ $# == 3 || $# == 4 ]] || { printf 'Usage: %s --require-hardware VID PID [PORT]\n' "$0" >&2; exit 2; }
VID=$2 PID=$3 PORT=${4:-}
TEST_ROOT=$(mktemp -d -p "$ROOT" .native-lab-usb-smoke.XXXXXXXX)
TEST_RUNTIME=$(mktemp -d /tmp/native-lab-usb-runtime.XXXXXXXX)
TEST_CONFIG=$(mktemp -d /tmp/native-lab-usb-config.XXXXXXXX)
export XDG_RUNTIME_DIR="$TEST_RUNTIME" XDG_CONFIG_HOME="$TEST_CONFIG"
mkdir "$TEST_ROOT/first" "$TEST_ROOT/second" "$TEST_ROOT/disabled" "$TEST_CONFIG/native-lab"
cleanup() {
    local result=$?
    trap - EXIT INT TERM HUP
    set +e
    for workspace in first second disabled; do
        (cd "$TEST_ROOT/$workspace" && "$ROOT/native-lab" stop --all) >/dev/null 2>&1
    done
    rm -rf -- "$TEST_ROOT" "$TEST_RUNTIME" "$TEST_CONFIG"
    exit "$result"
}
trap cleanup EXIT INT TERM HUP
python3 -I - "$TEST_CONFIG/native-lab/config.toml" "$TEST_ROOT" "$VID" "$PID" "$PORT" <<'PY'
import json, sys
from pathlib import Path
config, root, vid, pid, port = sys.argv[1:]
text = 'version=2\n[codex]\nimport_trusted_projects=false\n[usb]\ndefault="none"\n'
for name in ('first','second'):
    text += '\n[usb.workspaces.' + json.dumps(str(Path(root,name))) + ']\n'
    fields = dict(name='hardware-smoke',vid=vid,pid=pid)
    if port: fields['port']=port
    text += 'devices=[{' + ','.join(k+'='+json.dumps(v) for k,v in fields.items()) + '}]\n'
Path(config).write_text(text)
PY
for workspace in first second disabled; do
    (
        cd "$TEST_ROOT/$workspace"
        "$ROOT/native-lab" doctor usb
        "$ROOT/native-lab" run true
        "$ROOT/native-lab" doctor usb --session
        "$ROOT/native-lab" run true # Reuse must validate the existing USB session.
    )
done
printf 'PASS: authorized USBFS/libusb access, shared sessions, disabled isolation and reuse\n'
