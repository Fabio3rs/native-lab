"""USB authorization, mount isolation and diagnostics without physical hardware."""
import copy
import io
import os
from pathlib import Path
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from tests import test_gpu as baseline
policy = baseline.policy
usb = policy.usb


def rule(**kw):
    return dict(name='scope', vid='0783', pid='5725', **kw)


def request(**kw):
    return dict(devices=[rule(**kw)])


class FakeHost(usb.Host):
    def __init__(self, count=1):
        self.devices, self.nodes, self.files, self.links = {}, {}, {}, {}
        for i in range(count):
            port = f'1-{i+2}'
            physical = '/sys/devices/pci0000:00/usb1/' + port
            d = dict(port=port, sysfs=physical, vid='0783', pid='5725', serial='', busnum=1, devnum=i+3)
            self.devices['/sys/bus/usb/devices/' + port] = d
            path = f'/dev/bus/usb/001/{i+3:03d}'
            self.nodes[path] = dict(path=path, dev=7, ino=100+i, rdev=os.makedev(189, i+2), major=189, minor=i+2)
            self.files[physical+'/dev'] = f'189:{i+2}'
            self.links[f'/sys/dev/char/189:{i+2}'] = physical

    def paths(self):
        return sorted(self.devices)

    def device(self, path):
        if path not in self.devices:
            raise FileNotFoundError(path)
        return self.devices[path].copy()

    def read(self, path):
        return self.files[path]

    def realpath(self, path):
        return self.links.get(path, path)

    def node(self, path):
        return self.nodes[path].copy()


class USBTests(unittest.TestCase):
    def test_disabled_and_optional(self):
        self.assertEqual(usb.resolve(None), usb.disabled())
        self.assertEqual(usb.resolve(dict(devices=[])), usb.disabled())
        self.assertEqual(usb.resolve(request(required=False), host=FakeHost(0))['nodes'], [])
        with self.assertRaisesRegex(usb.USBError, 'not found'):
            usb.resolve(request(), host=FakeHost(0))

    def test_ambiguity_and_filters(self):
        with self.assertRaisesRegex(usb.USBError, 'ambiguous'):
            usb.resolve(request(required=False), host=FakeHost(2))
        result = usb.resolve(request(port='1-2'), host=FakeHost(2))
        self.assertEqual(result['nodes'][0]['path'], '/dev/bus/usb/001/003')
        host = FakeHost(2)
        host.devices['/sys/bus/usb/devices/1-3']['serial'] = 'serial'
        self.assertEqual(usb.resolve(request(serial='serial'), host=host)['devices'][0]['port'], '1-3')
        with self.assertRaises(usb.USBError):
            usb.resolve(request(serial='serial', port='1-2'), host=host)

    def test_duplicate_selection(self):
        req = dict(devices=[rule(), dict(name='other', vid='0783', pid='5725')])
        with self.assertRaisesRegex(usb.USBError, 'same device'):
            usb.resolve(req, host=FakeHost())

    def test_strict_parser(self):
        for bad in (dict(devices='all'), dict(devices=[dict(name='x', vid=783, pid='5725')]),
                    dict(devices=[rule(required=1)]), dict(devices=[rule(port='/dev/bus/usb/001/003')]),
                    dict(devices=[rule(), rule()]), dict(on_disconnect='ignore'),
                    dict(devices=[dict(rule(), path='/dev/mem')])):
            with self.subTest(bad=bad), self.assertRaises(usb.USBError):
                usb.parse_request(bad)
        for raw, version in (({}, 1), ({'default':'all'}, 2), ({'workspaces':{'relative': request()}}, 2),
                             ({'workspaces':{'/project': request(), '/project/.': request()}}, 2)):
            with self.subTest(raw=raw), self.assertRaises(usb.USBError):
                usb.parse_config(raw, version)
        self.assertEqual(usb.parse_config(None, 1), {})

    def test_frozen_identity(self):
        for key in ('ino', 'dev', 'minor', 'rdev'):
            host = FakeHost()
            resources = usb.resolve(request(), host=host)
            host.nodes['/dev/bus/usb/001/003'][key] += 1
            with self.subTest(key=key), self.assertRaises((usb.USBError, KeyError)):
                usb.revalidate(resources, host)
        for key, value in (('pid','0001'), ('serial','new'), ('devnum', 4), ('sysfs','/sys/devices/other')):
            host = FakeHost()
            resources = usb.resolve(request(), host=host)
            host.devices['/sys/bus/usb/devices/1-2'][key] = value
            with self.subTest(key=key), self.assertRaises(usb.USBError):
                usb.revalidate(resources, host)
        host = FakeHost()
        resources = usb.resolve(request(), host=host)
        host.devices.clear()
        with self.assertRaises(FileNotFoundError):
            usb.revalidate(resources, host)

    def test_sysfs_mismatch(self):
        host = FakeHost()
        host.links['/sys/dev/char/189:2'] = '/sys/devices/wrong'
        with self.assertRaisesRegex(usb.USBError, 'sysfs'):
            usb.resolve(request(), host=host)

    def test_manifest_rejects_injected_nodes(self):
        original = usb.resolve(request(), host=FakeHost())
        for mutate in (lambda r: r['nodes'][0].update(path='/dev/mem'),
                       lambda r: r['devices'][0].update(sysfs='/sys/devices/../etc'),
                       lambda r: r['nodes'][0].update(rdev=0),
                       lambda r: r['selection'][0].update(pid='ffff'),
                       lambda r: r.update(readonly_mounts=[dict(source='/dev', destination='/dev')]),
                       lambda r: r.update(devices=[])):
            r = copy.deepcopy(original)
            mutate(r)
            with self.assertRaises(usb.USBError):
                usb.validate_schema(r)

    def metadata(self, mode=stat.S_IFCHR|0o660, ino=1):
        return os.stat_result((mode, ino, 7, 1, 0, 0, 0, 0, 0, 0), {'st_rdev':os.makedev(189,2)})

    def test_open_checks(self):
        path = '/dev/bus/usb/001/003'
        for mode in (stat.S_IFREG, stat.S_IFLNK):
            with patch.object(usb.os, 'lstat', return_value=self.metadata(mode)), patch.object(usb.os, 'open') as opened:
                with self.assertRaises(usb.USBError):
                    usb.Host().node(path)
                opened.assert_not_called()
        with patch.object(usb.os, 'lstat', return_value=self.metadata()), patch.object(usb.os, 'open', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                usb.Host().node(path)
        with patch.object(usb.os, 'lstat', return_value=self.metadata()), patch.object(usb.os, 'open', return_value=99), patch.object(usb.os, 'close'), patch.object(usb.os, 'fstat', return_value=self.metadata(ino=2)):
            with self.assertRaisesRegex(usb.USBError, 'changed while opening'):
                usb.Host().node(path)
        with patch.object(usb.os, 'open') as opened:
            with self.assertRaises(usb.USBError):
                usb.Host().node('/dev/mem')
            opened.assert_not_called()


class USBPolicyTests(unittest.TestCase):
    compile = baseline.ConfigAndPolicyTests.compile
    gpu_table = baseline.ConfigAndPolicyTests.gpu_table

    def setUp(self):
        baseline.ConfigAndPolicyTests.setUp(self)
        self.usb_host = FakeHost()
        self.usb_patch = patch.object(usb, 'Host', return_value=self.usb_host)
        self.usb_patch.start()
        self.addCleanup(self.usb_patch.stop)

    def usb_table(self, extra=''):
        return f'\n[usb.workspaces."{self.workspace}"]\ndevices=[{{name="scope",vid="0783",pid="5725"{extra}}}]\n'

    def test_usb_and_gpu_mounts_and_digest(self):
        m = self.compile(self.usb_table()+self.gpu_table())
        encoded, _ = policy.emit_bwrap(m, '/mask')
        self.assertEqual(encoded.count(b'--ro-bind\0/sys\0/sys\0'), 1)
        self.assertIn(b'--dev-bind\0/dev/bus/usb/001/003\0/dev/bus/usb/001/003\0', encoded)
        self.assertNotIn(b'--dev-bind\0/dev/bus/usb\0', encoded)
        self.assertEqual(m['policy_digest'], self.compile(self.usb_table()+self.gpu_table())['policy_digest'])
        self.usb_host.nodes['/dev/bus/usb/001/003']['ino'] += 1
        self.assertNotEqual(m['policy_digest'], self.compile(self.usb_table()+self.gpu_table())['policy_digest'])
        disabled, _ = policy.emit_bwrap(self.compile(), '/mask')
        self.assertNotIn(b'/dev/bus', disabled)

    def test_v1_and_old_manifests(self):
        with self.assertRaises(usb.USBError):
            self.compile(self.usb_table(), 1)
        m = self.compile()
        m.pop('usb')
        m.update(policy_version=3, manifest_version=2)
        with self.assertRaisesRegex(policy.PolicyError, 'only be inspected'):
            policy.emit_bwrap(m, '/mask')

    def test_doctor_reports_each_problem(self):
        self.compile(self.usb_table())
        import ctypes
        with patch.object(usb, 'resolve', side_effect=PermissionError('denied')), patch.object(ctypes, 'CDLL', side_effect=OSError('missing libusb')):
            output = io.StringIO()
            with redirect_stdout(output):
                code = policy.doctor_usb(str(self.workspace))
            self.assertEqual(code, 1)
            self.assertIn('missing libusb', output.getvalue())
            self.assertIn('udev rules', output.getvalue())

    def test_saved_versions_remain_inspectable(self):
        import hashlib
        import json
        for version, manifest_version in ((2,1), (3,2), (4,3)):
            m = self.compile()
            m.update(policy_version=version, manifest_version=manifest_version)
            if version < 4:
                m.pop('usb')
            if version < 3:
                m.pop('gpu')
            m.pop('policy_digest')
            m['policy_digest'] = hashlib.sha256(json.dumps(m,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
            path = self.runtime/'saved.json'
            path.write_text(json.dumps(m))
            self.assertEqual(policy.load_manifest(path),m)

    def test_watcher_identity_checks(self):
        import json
        import sys
        m = self.compile(self.usb_table())
        manifest = self.runtime/'manifest.json'
        manifest.write_text(json.dumps(m))
        state_file = self.runtime/'watch.json'
        original = dict(heartbeat=policy.time.monotonic(), parent_pid=42, parent_start='99', state='ready', reason='', pid=12345, start_ticks='123', policy_digest=m['policy_digest'])
        expected = ['python3','-I',str(baseline.ROOT/'native-lab-usb-watch.py'),'--policy',str(manifest),'--state',str(state_file),'--parent-pid','42','--parent-start','99']
        args = ['policy','check-usb-watch','--policy',str(manifest),'--state',str(state_file)]
        for changes, alive, argv, succeeds in (({},True,expected,True), ({'heartbeat':0},True,expected,False), ({'heartbeat':float('nan')},True,expected,False), ({'heartbeat':policy.time.monotonic()+100},True,expected,False), ({'state':'revoked'},True,expected,False),
                 ({'policy_digest':'wrong'},True,expected,False), ({},False,expected,False), ({},True,['sleep','100'],False)):
            state_file.write_text(json.dumps(dict(original,**changes)))
            state_file.chmod(0o600)
            with patch.object(sys,'argv',args), patch.object(policy,'process_identity_matches',return_value=alive), patch.object(Path,'read_bytes',return_value=('\0'.join(argv)+'\0').encode()):
                if succeeds:
                    self.assertEqual(policy.main(),0)
                else:
                    with self.assertRaises(policy.PolicyError):
                        policy.main()

    def test_disabled_doctor_never_discovers_or_imports_monitor(self):
        self.compile()
        with patch.object(usb,'resolve',side_effect=AssertionError('unexpected discovery')), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(policy.doctor_usb(str(self.workspace)),0)
        self.assertIn('disabled',output.getvalue())

    def test_optional_absent_doctor_needs_no_dependencies(self):
        import sys
        import ctypes
        self.compile(self.usb_table(',required=false'))
        self.usb_host.devices.clear()
        with patch.dict(sys.modules, pyudev=None), patch.object(ctypes, 'CDLL', side_effect=AssertionError('unneeded library')), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(policy.doctor_usb(str(self.workspace)), 0)
        self.assertIn('all optional devices absent', output.getvalue())
