"""Real Bash supervisor with synthetic hardware/watcher, no privileges required."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class USBSupervisorTests(unittest.TestCase):
    def run_scenario(self, scenario):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            runtime = root / 'runtime'
            session = runtime / 'session'
            control = session / 'control'
            control.mkdir(parents=True)
            binary = root / 'bin'
            binary.mkdir()
            daemon = root / 'native-labd'
            daemon.write_text((ROOT/'native-labd').read_text().replace('readonly HOST_PATH=', f'readonly HOST_PATH={binary}:'))
            bootstrap = root/'native-lab-session'
            bootstrap.write_text('#!/bin/sh\nexit 0\n')
            bootstrap.chmod(0o700)
            policy = session/'resolved-policy.json'
            policy.write_text('{}')
            for name in ('native-lab-policy.py', 'native_lab_gpu.py', 'native_lab_usb.py'):
                (root/name).write_text((ROOT/name).read_text())
            helper = root/'policy.py'
            helper.write_text('''import json, os, pathlib, sys, time
command = sys.argv[1]
def arg(name): return sys.argv[sys.argv.index(name)+1]
if command == 'value': print('1')
elif command == 'summary': print('home=/home/test')
elif command == 'emit-bwrap':
    pathlib.Path(arg('--args-output')).write_bytes(b'--dev\\0/dev\\0')
    pathlib.Path(arg('--synthetic-output')).touch()
elif command == 'check-usb-watch':
    import importlib.util
    spec=importlib.util.spec_from_file_location('real_policy', pathlib.Path(__file__).with_name('native-lab-policy.py'))
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.load_manifest=lambda path: dict(policy_digest='0'*64)
    sys.exit(module.main())
''')
            watcher = root/'native-lab-usb-watch.py'
            watcher.write_text('''import json, os, pathlib, sys, time
state=pathlib.Path(sys.argv[sys.argv.index('--state')+1])
scenario=SCENARIO
state.with_name('watcher.pid').write_text(str(os.getpid()))
if scenario == 'before-ready': sys.exit(12)
state.write_text(json.dumps(dict(state='ready',pid=os.getpid(),heartbeat=time.monotonic(),
    start_ticks=pathlib.Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19],
    policy_digest='0'*64, parent_pid=int(sys.argv[sys.argv.index('--parent-pid')+1]),
    parent_start=sys.argv[sys.argv.index('--parent-start')+1])))
state.chmod(0o600)
control=state.parent/'control'
while not (control/'.mounts-release').exists(): time.sleep(.01)
if scenario == 'shutdown':
    import signal
    os.kill(os.getppid(), signal.SIGTERM)
    os.kill(os.getpid(), signal.SIGSTOP)
if scenario == 'stalled':
    import signal
    os.kill(os.getpid(), signal.SIGSTOP)
if scenario == 'blocked':
    while True: time.sleep(1)
if scenario == 'normal':
    while True: time.sleep(1)
if scenario == 'revoked':
    state.write_text(json.dumps(dict(state='revoked',reason='USB removed',pid=os.getpid())))
    print('USB removed',flush=True)
sys.exit(13)
'''.replace('SCENARIO', repr(scenario)))
            bwrap = binary/'bwrap'
            bwrap.write_text('''#!/usr/bin/python3
import pathlib, sys, time, os, signal
if SCENARIO in ('stalled', 'blocked', 'shutdown'): signal.signal(signal.SIGTERM, signal.SIG_IGN)
args=sys.argv
control=pathlib.Path(args[args.index('/run/native-lab-control', args.index('--bind'))-1])
(control.parent/'bwrap.pid').write_text(str(os.getpid()))
(control/'.mounts-ready').touch()
while not (control/'.mounts-release').exists(): time.sleep(.01)
(control.parent/'released').touch()
if SCENARIO == 'normal': sys.exit(0)
while True: time.sleep(1)
'''.replace('SCENARIO', repr(scenario)))
            bwrap.chmod(0o700)
            args=['bash',str(daemon)]
            for key,value in dict(workspace=workspace, session_dir=session,session_id='test',profile='default',policy_version=4,policy_digest='0'*64,policy_file=policy,policy_helper=helper,runtime_root=runtime).items():
                args += ['--'+key.replace('_','-'),str(value)]
            result=subprocess.run(args,capture_output=True,text=True,timeout=12)
            for name in ('watcher.pid','bwrap.pid'):
                pidfile=session/name
                if pidfile.exists():
                    pid=int(pidfile.read_text())
                    self.assertFalse(Path(f'/proc/{pid}').exists(), f'orphan process {pid}')
            return result, (session/'released').exists()

    def test_watcher_failure_before_ready(self):
        result,released=self.run_scenario('before-ready')
        self.assertNotEqual(result.returncode,0)
        self.assertFalse(released)
        self.assertIn('watcher exited before readiness',result.stderr)

    def test_removal_stops_session(self):
        result,released=self.run_scenario('revoked')
        self.assertNotEqual(result.returncode,0)
        self.assertTrue(released)
        self.assertIn('revoking session',result.stderr)

    def test_watcher_crash_stops_session(self):
        result,released=self.run_scenario('crash')
        self.assertNotEqual(result.returncode,0)
        self.assertTrue(released)
        self.assertIn('revoking session',result.stderr)

    def test_normal_exit_cleans_watcher(self):
        result,released=self.run_scenario('normal')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(released)

    def test_stopped_watcher_and_term_ignoring_sandbox_are_killed(self):
        result, released = self.run_scenario('stalled')
        self.assertTrue(released)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('revoking session', result.stderr)

    def test_blocked_watcher_expires(self):
        result, released = self.run_scenario('blocked')
        self.assertTrue(released)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('revoking session', result.stderr)

    def test_shutdown_finishes_within_launcher_grace(self):
        started = time.monotonic()
        _, released = self.run_scenario('shutdown')
        self.assertTrue(released)
        self.assertLess(time.monotonic() - started, 8)
