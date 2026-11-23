"""Trusted USBFS authorization. Discovery never executes workspace code."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path


class USBError(ValueError):
    pass


def fail(message):
    raise USBError(message)


HEX = re.compile(r"[0-9a-f]{4}\Z")
PORT = re.compile(r"[1-9][0-9]*-[1-9][0-9]*(?:\.[1-9][0-9]*)*\Z")
NODE = re.compile(r"/dev/bus/usb/[0-9]{3}/[0-9]{3}\Z")


def string(value, label):
    if not isinstance(value, str) or not value or any(c in value for c in '\0\r\n'):
        fail(f"invalid USB {label}")
    return value


def table(value, keys, label):
    if not isinstance(value, dict) or set(value) - keys:
        fail(f"invalid/unknown USB {label} keys")
    return value


def parse_request(raw):
    table(raw, {'devices', 'on_disconnect'}, 'workspace')
    if raw.get('on_disconnect', 'stop-session') != 'stop-session':
        fail('USB on_disconnect must be stop-session')
    devices = raw.get('devices', [])
    if not isinstance(devices, list):
        fail('USB devices must be an array')
    result, names = [], set()
    for entry in devices:
        table(entry, {'name', 'vid', 'pid', 'serial', 'port', 'required'}, 'device')
        name = string(entry.get('name'), 'name')
        if name in names:
            fail('duplicate USB device name')
        names.add(name)
        rule = {'name': name}
        for key in ('vid', 'pid'):
            rule[key] = string(entry.get(key), key).lower()
            if not HEX.fullmatch(rule[key]):
                fail(f'USB {key} must contain four hexadecimal digits')
        for key in ('serial', 'port'):
            if key in entry:
                rule[key] = string(entry[key], key)
        if 'port' in rule and not PORT.fullmatch(rule['port']):
            fail('invalid USB port topology')
        rule['required'] = entry.get('required', True)
        if type(rule['required']) is not bool:
            fail('USB required must be boolean')
        result.append(rule)
    return dict(on_disconnect='stop-session', devices=sorted(result, key=lambda r: r['name']))


def parse_config(raw, version):
    if raw is not None and version != 2:
        fail('[usb] requires NativeLab config version = 2')
    raw = table({} if raw is None else raw, {'default', 'workspaces'}, 'config')
    if raw.get('default', 'none') != 'none':
        fail('usb.default must be none')
    workspaces = raw.get('workspaces', {})
    if not isinstance(workspaces, dict):
        fail('usb.workspaces must be a table')
    result = {}
    for path, request in workspaces.items():
        if not os.path.isabs(string(path, 'workspace')):
            fail('USB workspace must be absolute')
        path = os.path.realpath(path)
        if path in result:
            fail('conflicting USB workspace aliases')
        result[path] = parse_request(request)
    return result


def disabled():
    return dict(selection=[], devices=[], nodes=[], readonly_mounts=[], on_disconnect='stop-session')


class Host:
    def paths(self):
        return sorted(str(p) for p in Path('/sys/bus/usb/devices').glob('*') if PORT.fullmatch(p.name))

    def read(self, path):
        return Path(path).read_text().strip()

    def realpath(self, path):
        return os.path.realpath(path)

    def device(self, path):
        physical = self.realpath(path)
        if not physical.startswith('/sys/devices/') or os.path.normpath(physical) != physical:
            fail('invalid USB sysfs identity')
        serial = ''
        try:
            serial = self.read(path + '/serial')
        except FileNotFoundError:
            pass
        return dict(port=os.path.basename(path), sysfs=physical,
                    vid=self.read(path + '/idVendor').lower(), pid=self.read(path + '/idProduct').lower(),
                    serial=serial, busnum=int(self.read(path + '/busnum')), devnum=int(self.read(path + '/devnum')))

    def node(self, path):
        if not NODE.fullmatch(path):
            fail('arbitrary USB device path')
        for parent in Path(path).parents:
            if stat.S_ISLNK(os.lstat(parent).st_mode):
                fail(f'USB device parent is a symlink: {parent}')
        s = os.lstat(path)
        if not stat.S_ISCHR(s.st_mode):
            fail(f'USB node must be a non-symlink character device: {path}')
        identity = lambda m: (m.st_dev, m.st_ino, m.st_rdev)
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            if identity(os.fstat(fd)) != identity(s) or identity(os.lstat(path)) != identity(s):
                fail(f'USB identity changed while opening: {path}')
        finally:
            os.close(fd)
        return dict(path=path, dev=s.st_dev, ino=s.st_ino, rdev=s.st_rdev,
                    major=os.major(s.st_rdev), minor=os.minor(s.st_rdev))


def discover(host):
    result = []
    for path in host.paths():
        try:
            result.append(host.device(path))
        except FileNotFoundError:
            continue  # An unrelated device may disappear during enumeration.
    return result


def matches(rule, device):
    return all(device[k] == rule[k] for k in ('vid', 'pid', 'serial', 'port') if k in rule)


def validate_node(device, host):
    path = f"/dev/bus/usb/{device['busnum']:03d}/{device['devnum']:03d}"
    node = host.node(path)
    number = f"{node['major']}:{node['minor']}"
    if host.read(device['sysfs'] + '/dev') != number or host.realpath('/sys/dev/char/' + number) != device['sysfs']:
        fail(f'USB node does not match sysfs: {path}')
    if host.device('/sys/bus/usb/devices/' + device['port']) != device:
        fail(f'USB physical identity changed: {path}')
    return node


def resolve(request, workspace=None, host=None):
    if request is None:
        return disabled()
    request = parse_request(request)
    if not request['devices']:
        return disabled()
    host = host or Host()
    found = discover(host)
    resources = disabled()
    resources['selection'] = request['devices']
    selected = set()
    for rule in request['devices']:
        candidates = [d for d in found if matches(rule, d)]
        if len(candidates) > 1:
            fail(f"ambiguous USB selection: {rule['name']}")
        if not candidates:
            if rule['required']:
                fail(f"required USB device not found: {rule['name']}")
            continue
        device = candidates[0]
        if device['sysfs'] in selected:
            fail('multiple USB rules select the same device')
        selected.add(device['sysfs'])
        resources['devices'].append(dict(name=rule['name'], **device))
        resources['nodes'].append(validate_node(device, host))
    if resources['nodes']:
        resources['readonly_mounts'] = [dict(source='/sys', destination='/sys')]
    validate_schema(resources)
    return resources


def validate_schema(resources):
    if not isinstance(resources, dict) or set(resources) != set(disabled()):
        fail('invalid USB manifest schema')
    request = parse_request(dict(devices=resources['selection'], on_disconnect=resources['on_disconnect']))
    if request['devices'] != resources['selection']:
        fail('noncanonical USB selection')
    rules = {r['name']: r for r in request['devices']}
    if not isinstance(resources['devices'], list) or not isinstance(resources['nodes'], list):
        fail('invalid USB devices/nodes')
    names, paths = set(), set()
    for d in resources['devices']:
        if not isinstance(d, dict) or set(d) != {'name', 'vid', 'pid', 'serial', 'port', 'sysfs', 'busnum', 'devnum'}:
            fail('invalid USB physical schema')
        for key in ('name', 'vid', 'pid', 'port', 'sysfs'):
            string(d[key], key)
        if not isinstance(d['serial'], str) or any(c in d['serial'] for c in '\0\r\n'):
            fail('invalid USB serial')
        if not HEX.fullmatch(d['vid']) or not HEX.fullmatch(d['pid']) or not PORT.fullmatch(d['port']):
            fail('invalid USB identity')
        if not d['sysfs'].startswith('/sys/devices/') or os.path.normpath(d['sysfs']) != d['sysfs'] or os.path.basename(d['sysfs']) != d['port']:
            fail('invalid USB sysfs path')
        if any(type(d[k]) is not int or not 1 <= d[k] <= limit for k, limit in (('busnum', 999), ('devnum', 127))):
            fail('invalid USB address')
        if int(d['port'].split('-')[0]) != d['busnum']:
            fail('USB port/bus mismatch')
        if d['name'] not in rules or d['name'] in names or not matches(rules[d['name']], d):
            fail('USB device does not match authorization')
        names.add(d['name'])
        path = f"/dev/bus/usb/{d['busnum']:03d}/{d['devnum']:03d}"
        if path in paths:
            fail('duplicate USB node')
        paths.add(path)
    if any(r['required'] and r['name'] not in names for r in rules.values()):
        fail('required USB device missing from manifest')
    actual = set()
    for n in resources['nodes']:
        if not isinstance(n, dict) or set(n) != {'path', 'dev', 'ino', 'rdev', 'major', 'minor'}:
            fail('invalid USB node schema')
        if not isinstance(n['path'], str) or n['path'] not in paths or n['path'] in actual:
            fail('unexpected USB node')
        if any(type(n[k]) is not int or n[k] < 0 for k in ('dev', 'ino', 'rdev', 'major', 'minor')):
            fail('invalid USB node identity')
        if n['rdev'] > (1 << 64) - 1:
            fail('invalid USB rdev range')
        if os.major(n['rdev']) != n['major'] or os.minor(n['rdev']) != n['minor']:
            fail('USB major/minor mismatch')
        actual.add(n['path'])
    if actual != paths or resources['readonly_mounts'] != ([dict(source='/sys', destination='/sys')] if paths else []):
        fail('USB mounts do not match authorization')


def revalidate(resources, host=None):
    validate_schema(resources)
    host = host or Host()
    nodes = {n['path']: n for n in resources['nodes']}
    for entry in resources['devices']:
        expected = nodes[f"/dev/bus/usb/{entry['busnum']:03d}/{entry['devnum']:03d}"]
        device = {k: v for k, v in entry.items() if k != 'name'}
        actual = host.device('/sys/bus/usb/devices/' + device['port'])
        if actual != device or validate_node(device, host) != expected:
            fail(f"USB identity changed: {entry['name']}")


def summary(resources):
    validate_schema(resources)
    lines = [f"USB:             {'enabled' if resources['nodes'] else 'disabled'}"]
    for d in resources['devices']:
        lines.append(f"USB device:      {d['name']} {d['vid']}:{d['pid']} port={d['port']} serial={d['serial'] or '-'}")
    for rule in resources['selection']:
        if rule['name'] not in {d['name'] for d in resources['devices']}:
            lines.append(f"USB optional:    {rule['name']} absent")
    return lines
