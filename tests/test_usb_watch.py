"""Deterministic event/race tests for USB revocation."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('watcher', Path(__file__).resolve().parents[1] / 'native-lab-usb-watch.py')
watcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watcher)


class Monitor:
    def __init__(self, events, clock):
        self.events = list(events)
        self.started = False
        self.clock = clock

    def start(self):
        self.started = True

    def poll(self, timeout):
        if timeout:
            self.clock[0] += timeout
        return self.events.pop(0) if self.events else None


def event(action, path='/devices/usb1/1-2'):
    return SimpleNamespace(action=action, device_path=path)


class WatchTests(unittest.TestCase):
    resources = dict(devices=[dict(sysfs='/sys/devices/usb1/1-2')])

    def run_watch(self, events, reconcile=None, parent=None):
        clock = [0]
        monitor = Monitor(events, clock)
        ready = Mock()
        checks = reconcile or Mock()
        if parent is None:
            parent = Mock(side_effect=[True, True, False])
        with self.assertRaises((watcher.policy.usb.USBError, OSError)) as error:
            watcher.watch(self.resources, monitor, checks, ready, parent, lambda: clock[0])
        self.assertTrue(monitor.started)
        return str(error.exception), ready, checks

    def test_queued_removal_blocks_readiness(self):
        reason, ready, _ = self.run_watch([event('remove')])
        self.assertIn('removed', reason)
        ready.assert_not_called()

    def test_reconcile_failure_blocks_readiness(self):
        reason, ready, _ = self.run_watch([], Mock(side_effect=OSError('identity changed')))
        self.assertIn('identity changed', reason)
        ready.assert_not_called()

    def test_removal_after_ready_is_irrevocable(self):
        reason, ready, _ = self.run_watch([None, event('remove'), event('add')])
        self.assertIn('removed', reason)
        ready.assert_called_once()

    def test_unrelated_events_do_not_revoke(self):
        reason, ready, checks = self.run_watch([None, event('remove', '/devices/usb1/1-3'), None])
        self.assertIn('supervisor exited', reason)
        ready.assert_called_once()
        self.assertGreaterEqual(checks.call_count, 2)

    def test_periodic_reconciliation_catches_lost_event(self):
        reason, ready, _ = self.run_watch([None], Mock(side_effect=[None, PermissionError('lost access')]))
        self.assertIn('lost access', reason)
        ready.assert_called_once()

    def test_change_reconciles(self):
        reason, ready, _ = self.run_watch([None, event('change')], Mock(side_effect=[None, OSError('changed')]))
        self.assertIn('changed', reason)
        ready.assert_called_once()

    def test_monitor_failure(self):
        monitor = Mock()
        monitor.poll.side_effect = OSError('monitor failed')
        ready = Mock()
        with self.assertRaises(OSError):
            watcher.watch(self.resources, monitor, Mock(), ready, lambda: True)
        ready.assert_not_called()

    def test_heartbeat_only_follows_successful_reconciliation(self):
        clock = [0]
        monitor = Monitor([], clock)
        heartbeat = Mock()
        checks = Mock(side_effect=[None, None, OSError('blocked or failed')])
        with self.assertRaises(OSError):
            watcher.watch(self.resources, monitor, checks, Mock(), lambda: True,
                          lambda: clock[0], heartbeat=heartbeat)
        heartbeat.assert_called_once()

    def test_adopted_watcher_refuses_startup(self):
        args = ['watch', '--policy', '/policy', '--state', '/state',
                '--parent-pid', '12345', '--parent-start', '123']
        with patch.object(watcher.sys, 'argv', args), patch.object(watcher.policy, 'load_manifest', return_value={'policy_digest':'digest'}), patch.object(watcher.os, 'getppid', return_value=1), patch.object(watcher.policy, 'atomic_write') as write:
            self.assertEqual(watcher.main(), 1)
        self.assertIn(b'supervisor exited before watcher startup', write.call_args.args[1])
