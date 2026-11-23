#!/usr/bin/python3
"""Host-only USB authorization monitor."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import sys
import time

spec = importlib.util.spec_from_file_location('policy', Path(__file__).with_name('native-lab-policy.py'))
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


def watch(resources, monitor, reconcile, ready, parent_alive, clock=time.monotonic, heartbeat=lambda: None):
    # Subscribe before checking the snapshot, then consume already queued removals.
    monitor.start()
    ports = {d['sysfs'][4:] for d in resources['devices']}

    def event_check(event):
        if event is not None and event.device_path in ports:
            if event.action == 'remove':
                raise policy.usb.USBError(f'USB removed: {event.device_path}')
            reconcile()

    reconcile()
    while True:
        event = monitor.poll(timeout=0)
        if event is None:
            break
        event_check(event)
    ready()
    deadline = clock() + 1
    while parent_alive():
        event_check(monitor.poll(timeout=max(0, deadline - clock())))
        if clock() >= deadline:
            reconcile()
            heartbeat()
            deadline = clock() + 1
    raise policy.usb.USBError('USB supervisor exited')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--policy', required=True)
    parser.add_argument('--state', required=True)
    parser.add_argument('--parent-pid', required=True, type=int)
    parser.add_argument('--parent-start', required=True)
    args = parser.parse_args()
    manifest = policy.load_manifest(Path(args.policy))
    start = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]

    def report(state, reason=''):
        policy.atomic_write(Path(args.state), (json.dumps(dict(state=state, reason=reason,
            pid=os.getpid(), start_ticks=start, policy_digest=manifest['policy_digest'],
            heartbeat=time.monotonic(), parent_pid=args.parent_pid, parent_start=args.parent_start)) + '\n').encode())

    def parent_alive():
        return (args.parent_pid > 1 and os.getppid() == args.parent_pid
                and policy.process_identity_matches(args.parent_pid, args.parent_start))

    try:
        if not parent_alive():
            raise policy.usb.USBError('USB supervisor exited before watcher startup')
        import pyudev
        monitor = pyudev.Monitor.from_netlink(pyudev.Context())
        monitor.filter_by('usb', 'usb_device')
        watch(manifest['usb'], monitor, lambda: policy.usb.revalidate(manifest['usb']),
              lambda: report('ready'), parent_alive, heartbeat=lambda: report('ready'))
    except Exception as error:
        report('revoked', str(error))
        print(f'native-lab-usb-watch: revoked: {error}', file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
