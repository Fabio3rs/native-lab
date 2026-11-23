#!/usr/bin/python3
"""Read-only USB diagnostics in an existing sandbox; never claim/reset devices."""
import ctypes as C
import importlib.util
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location('policy', Path(__file__).with_name('native-lab-policy.py'))
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


class Descriptor(C.Structure):
    _fields_ = [('length', C.c_uint8), ('type', C.c_uint8), ('usb', C.c_uint16),
                ('device_class', C.c_uint8), ('subclass', C.c_uint8), ('protocol', C.c_uint8),
                ('packet_size', C.c_uint8), ('vid', C.c_uint16), ('pid', C.c_uint16),
                ('device', C.c_uint16), ('manufacturer', C.c_uint8), ('product', C.c_uint8),
                ('serial', C.c_uint8), ('configurations', C.c_uint8)]


def probe(resources):
    policy.usb.revalidate(resources)
    expected_paths = {n['path'] for n in resources['nodes']}
    actual_paths = {str(p) for p in Path('/dev/bus/usb').glob('*/*')}
    if actual_paths != expected_paths:
        raise RuntimeError('USBFS node set does not match authorization')
    if not expected_paths:
        if Path('/dev/bus/usb').exists():
            raise RuntimeError('USBFS unexpectedly exposed without devices')
        print('USB disabled: no USBFS device nodes')
        return
    lib = C.CDLL('libusb-1.0.so.0')
    pointer = C.c_void_p
    signatures = {
        'libusb_init': ([C.POINTER(pointer)], C.c_int),
        'libusb_exit': ([pointer], None),
        'libusb_get_device_list': ([pointer, C.POINTER(C.POINTER(pointer))], C.c_ssize_t),
        'libusb_free_device_list': ([C.POINTER(pointer), C.c_int], None),
        'libusb_get_bus_number': ([pointer], C.c_uint8),
        'libusb_get_device_address': ([pointer], C.c_uint8),
        'libusb_get_device_descriptor': ([pointer, C.POINTER(Descriptor)], C.c_int),
        'libusb_open': ([pointer, C.POINTER(pointer)], C.c_int),
        'libusb_close': ([pointer], None),
        'libusb_error_name': ([C.c_int], C.c_char_p),
    }
    for name, (args, result) in signatures.items():
        function = getattr(lib, name)
        function.argtypes, function.restype = args, result

    def checked(result, operation):
        if result < 0:
            raise RuntimeError(f'{operation}: {lib.libusb_error_name(result).decode()}')
        return result

    context = pointer()
    checked(lib.libusb_init(C.byref(context)), 'libusb initialization')
    devices = C.POINTER(pointer)()
    try:
        count = checked(lib.libusb_get_device_list(context, C.byref(devices)), 'USB enumeration')
        found = set()
        selected = {(d['busnum'], d['devnum']): d for d in resources['devices']}
        for i in range(count):
            device = devices[i]
            address = (lib.libusb_get_bus_number(device), lib.libusb_get_device_address(device))
            if address not in selected:
                continue
            expected = selected[address]
            desc = Descriptor()
            checked(lib.libusb_get_device_descriptor(device, C.byref(desc)), 'read descriptor')
            if (desc.vid, desc.pid) != (int(expected['vid'], 16), int(expected['pid'], 16)):
                raise RuntimeError('libusb identity differs from manifest')
            handle = pointer()
            checked(lib.libusb_open(device, C.byref(handle)), 'libusb open')
            lib.libusb_close(handle)
            found.add(address)
            print(f"USB OK: {expected['name']} {desc.vid:04x}:{desc.pid:04x}; descriptors and libusb open after SSH")
        if found != set(selected):
            raise RuntimeError('libusb did not enumerate all authorized devices')
        policy.usb.revalidate(resources)
    finally:
        if devices:
            lib.libusb_free_device_list(devices, 1)
        lib.libusb_exit(context)


def main():
    resources = policy.load_manifest(Path(__file__).with_name('resolved-policy.json')).get('usb', policy.usb.disabled())
    try:
        probe(resources)
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(f'USB sandbox FAILED: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
