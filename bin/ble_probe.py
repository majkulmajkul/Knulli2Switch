#!/usr/bin/env python3
"""Switch2Bridge v0.4.3: Switch 2-shaped BLE peripheral protocol probe.

This build exposes the publicly documented Switch 2 Pro Controller GATT
service and records host commands. It is an investigation scaffold, not yet
a working Switch 2 controller: command ACKs, identity/calibration memory,
input reports, pairing and rumble are deliberately not emulated yet.
"""
import sys, time, signal, traceback, fcntl, argparse, os, subprocess, shutil, atexit
from pathlib import Path
import socket, struct, ctypes, re

VERSION = '0.4.3'
LOG = Path('/userdata/system/logs/knulli2switch.log')
REP = Path('/userdata/system/logs/knulli2switch-diagnostics.txt')
LOCK = Path('/userdata/system/run/switch2bridge.lock')
DEFAULT_TIMEOUT = 600
DEBUGFS = Path("/sys/kernel/debug/bluetooth")
FAST_INTERVAL = (32, 64)  # 20–40 ms, 0.625 ms units

# Independently implemented from ESPP source and public protocol tables.
# Values in the profile are UUIDs and the reference *value* handles, not
# requests for BlueZ to use those handles (its built-in services occupy them).
COMPANY_ID = 0x0553
MFG = bytes.fromhex("01 00 03 7e 05 69 20 00 01 00 00 00 00 00 00 00 0f 00 00 00 00 00 00 00")
EXPECTED_ADV = bytes.fromhex("02 01 06 1b ff") + COMPANY_ID.to_bytes(2, "little") + MFG
APP = '/com/switch2bridge/app'
AD_PATH = '/com/switch2bridge/advertisement0'
SERVICES = (
    ('00c5af5d-1964-4e30-8f51-1956f96bd280', (
        ('svc1_read1','00c5af5d-1964-4e30-8f51-1956f96bd281','read',0x03,None),
        ('svc1_write','00c5af5d-1964-4e30-8f51-1956f96bd282','write',0x05,None),
        ('svc1_read2','00c5af5d-1964-4e30-8f51-1956f96bd283','read',0x07,None),
    )),
    ('ab7de9be-89fe-49ad-828f-118f09df7fd0', (
        ('common_input','ab7de9be-89fe-49ad-828f-118f09df7fd2','read notify',0x0a,'rate'),
        ('pro2_input','7492866c-ec3e-4619-8258-32755ffcc0f8','read notify',0x0e,'rate'),
        ('rumble','cc483f51-9258-427d-a939-630c31f72b05','write-without-response',0x12,None),
        ('command','649d4ac9-8eb7-4e6c-af44-1ea54fe5f005','write-without-response',0x14,None),
        ('vib_command','3dacbc7e-6955-40b5-8eaf-6f9809e8b379','write-without-response',0x16,None),
        ('firmware','4147423d-fdae-4df7-a4f7-d23e5df59f8d','write-without-response',0x18,None),
        ('response1','c765a961-d9d8-4d36-a20a-5315b111836a','notify',0x1a,'response'),
        ('response2','506d9f7d-4278-4e95-a549-326ba77657e0','notify',0x1e,'response'),
        ('unknown_input1','d3bd69d2-841c-4241-ab15-f86f406d2a80','notify',0x22,'response'),
        ('unknown_input2','ab7de9be-89fe-49ad-828f-118f09df7fde','read notify',0x26,'rate'),
        ('unknown_output','ab7de9be-89fe-49ad-828f-118f09df7fdf','write-without-response',0x2a,None),
        ('audio_output','cc483f51-9258-427d-a939-630c31f72b06','write-without-response',0x2c,None),
        ('audio_input','7492866c-ec3e-4619-8258-32755ffcc0f9','read notify',0x2e,'rate'),
        ('audio_command','3dacbc7e-6955-40b5-8eaf-6f9809e8b380','write-without-response',0x32,None),
    )),
)
DESCRIPTORS = {
    'rate': '679d5510-5a24-4dee-9557-95df80486ecb',
    'response': 'b746df8c-f358-495b-9cd2-e3bbeda4f979',
}
HCI_LIMIT = 16 * 1024 * 1024

def decode_header(payload):
    if len(payload) < 8 or payload[1] != 0x91:
        return None
    return (payload[0], payload[2], payload[3], payload[5], len(payload)-8)

def exit_combo(pressed):
    if 311 in pressed:
        if 312 in pressed: return 'Function+Start'
    return None

# Linux HCI monitor channel is passive: no HCI commands are transmitted.
SNOOP_HEADER = struct.pack('>8sII', b'btsnoop\x00', 1, 2001)
SNOOP_EPOCH = 0x00dcddb30f2f8000
KNOWN_PEER = 'C8:91:43:01:53:57'

def peer_path(adapter, address):
    if not re.fullmatch(r'[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}', address):
        raise ValueError('Expected Bluetooth address XX:XX:XX:XX:XX:XX')
    return adapter + '/dev_' + address.upper().replace(':', '_')

def monitor_record(frame, index, timestamp_us):
    if len(frame) < 6: return None
    opcode, adapter, length = struct.unpack_from('<HHH', frame)
    if adapter != index or length != len(frame)-6: return None
    # Retain transport packets only, not monitor/control messages from other apps.
    if opcode not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10): return None
    return struct.pack('>IIIIQ', length, length, (adapter << 16) | opcode,
                       0, timestamp_us + SNOOP_EPOCH) + frame[6:]

class IntervalGuard:
    """Temporary adapter-wide debugfs setting, restored after advertising stops."""
    def __init__(self, directory):
        self.files = [directory / 'adv_min_interval', directory / 'adv_max_interval']
        self.original = None
        self.expected = None

    def read(self):
        pair = tuple(int(p.read_text().strip()) for p in self.files)
        if not (32 <= pair[0] <= pair[1] <= 16384):
            raise ValueError('Unexpected kernel interval: %r' % (pair,))
        return pair

    def change(self, target):
        if not (32 <= target[0] <= target[1] <= 16384):
            raise ValueError('Invalid advertising interval')
        current = self.read()
        if current != self.expected:
            raise RuntimeError('Interval settings changed outside Switch2Bridge: %r' % (current,))
        # Kernel rejects min > max at any intermediate step.
        order = (1, 0) if target[0] > current[1] else (0, 1)
        for index in order:
            if current[index] == target[index]: continue
            if self.read() != current:
                raise RuntimeError('Concurrent interval change')
            self.files[index].write_text(str(target[index]) + '\n')
            next_pair = list(current); next_pair[index] = target[index]
            self.expected = tuple(next_pair)
            current = self.read()
            if current != self.expected:
                raise RuntimeError('Kernel interval readback differs from requested value')

    def apply(self):
        self.original = self.expected = self.read()
        log('Kernel advertising interval original: %s units (%s ms)' %
            (self.original, tuple(x * .625 for x in self.original)))
        report('ORIGINAL INTERVAL', str(self.original))
        try:
            self.change(FAST_INTERVAL)
        except Exception:
            self.restore()
            raise
        log('Kernel advertising interval readback: %s units (20–40 ms)' % (self.expected,))
        report('FAST INTERVAL', 'Kernel readback 32–64 units (20–40 ms); HCI controller confirmation pending.')

    def restore(self):
        if self.original is None: return True
        try:
            self.change(self.original)
            log('Kernel advertising interval restored and verified: %s' % (self.original,))
            report('INTERVAL RESTORED', str(self.original))
            self.original = None
            return True
        except Exception as e:
            log('INTERVAL RESTORE WARNING: %s; original=%s' % (e,self.original))
            report('INTERVAL RESTORE WARNING', '%s; original=%s. Reboot or restore manually.' % (e,self.original))
            return False

def summarize_hci(frame):
    """Report only advertising commands, not sensitive pairing payloads."""
    if len(frame) < 6: return None
    kind, index, length = struct.unpack_from('<HHH', frame)
    p = frame[6:]
    if length != len(p): return None
    if kind == 2 and len(p) >= 3:
        cmd, plen = struct.unpack_from('<HB', p)
        data = p[3:]
        if len(data) != plen: return None
        if cmd == 0x0c24 and len(data)==3:
            return 'HCI Write Class of Device: 0x%06x' % int.from_bytes(data,'little')
        if cmd == 0x2006 and len(data) == 15:
            low, high, advtype = struct.unpack_from('<HHB', data)
            return 'HCI LE Set Advertising Parameters: %.3f–%.3f ms type=0x%02x own_addr_type=%d channels=0x%02x' % (low*.625, high*.625, advtype, data[5], data[13])
        if cmd in (0x2008, 0x2009) and len(data) == 32 and data[0] <= 31:
            value = data[1:1+data[0]]
            detail = ' (matches target)' if cmd == 0x2008 and value == EXPECTED_ADV else ''
            return 'HCI LE Set %s Data: %s%s' % ('Advertising' if cmd == 0x2008 else 'Scan Response', value.hex(' '), detail)
        if cmd == 0x200a and len(data) == 1:
            return 'HCI LE Set Advertising Enable: %s' % bool(data[0])
    if kind == 3 and len(p)==6 and p[:2]==b'\x05\x04':
        reason=p[5]
        label={0x13:'remote termination',0x16:'local host termination',0x08:'connection timeout'}.get(reason,'see Bluetooth error codes')
        return 'HCI Disconnect Complete: status=0x%02x handle=0x%04x reason=0x%02x (%s)'%(p[2],int.from_bytes(p[3:5],'little'),reason,label)
    if kind == 3 and len(p) >= 6 and p[0] == 0x0e and len(p) == p[1]+2:
        cmd = int.from_bytes(p[3:5], 'little')
        if cmd in (0x0c24,0x2006,0x2008,0x2009,0x200a):
            return 'HCI command 0x%04x complete: status=0x%02x' % (cmd,p[5])
    return None

class PeerTracker:
    """Only disconnect the configured console, not other Bluetooth devices."""
    def __init__(self, path, managed):
        self.path = path
        self.initial = self.connected(managed)
        self.owned = False
        self.armed = False

    def connected(self, managed):
        return bool(managed.get(self.path, {}).get('org.bluez.Device1', {}).get('Connected', False))

    def observe(self, path, connected):
        if str(path) != self.path: return
        if not connected:
            self.initial = False
            self.owned = False
        elif self.armed and not self.initial and not self.owned:
            self.owned = True
            log('Tracking new Switch 2 session peer: ' + self.path)

    def reconcile(self, managed):
        self.observe(self.path, self.connected(managed))

class HCICapture:
    def __init__(self):
        self.proc = None
        self.sock = None
        self.out = None
        self.index = None
        self.count = 0
        self.run_id = time.strftime('%Y%m%d-%H%M%S') + '-' + str(os.getpid()) + '-' + str(time.time_ns())[-9:]
        self.path = LOG.parent / ('knulli2switch-hci-' + self.run_id + '.btsnoop')
        self.stderr_path = LOG.parent / ('knulli2switch-hci-status-' + self.run_id + '.txt')

    def start(self, adapter_path):
        self.index = int(adapter_path.rsplit('hci',1)[1])
        try:
            self.stderr_path.write_text('')
            exe = shutil.which('btmon')
            if exe:
                # Create with restricted permissions before btmon opens it.
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                with self.stderr_path.open('w') as err:
                    self.proc = subprocess.Popen([exe, '-i', str(self.index), '-w', str(self.path)],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
                log('HCI capture started with btmon: %s pid=%d' % (self.path, self.proc.pid))
            else:
                log('btmon missing; attempting passive Linux HCI monitor socket')
                self.start_native()
            report('HCI CAPTURE', str(self.path) + ' (may contain sensitive Bluetooth traffic; share only if comfortable)')
            atexit.register(self.stop)
        except Exception as e:
            error('HCI capture unavailable: %s: %s' % (type(e).__name__, e))
            report('HCI CAPTURE', 'Unavailable: %s; D-Bus event logging remains active.' % e)
            self.stop()

    def start_native(self):
        # Linux sockaddr_hci: family, device, channel (native endian u16).
        # Python's ordinary HCI bind is not portable across builds for channel 2.
        self.sock = socket.socket(getattr(socket, 'AF_BLUETOOTH', 31), socket.SOCK_RAW,
                                  getattr(socket, 'BTPROTO_HCI', 1))
        libc = ctypes.CDLL(None, use_errno=True)
        bind = libc.bind
        bind.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
        bind.restype = ctypes.c_int
        addr = ctypes.create_string_buffer(struct.pack('=HHH', 31, 0xffff, 2))
        if bind(self.sock.fileno(), addr, 6) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        self.sock.setblocking(False)
        try: self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
        except OSError: pass
        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        self.out = os.fdopen(fd, 'wb')
        self.out.write(SNOOP_HEADER)
        self.out.flush()
        self.stderr_path.write_text('Native passive HCI monitor; timestamps are userspace receive times; kernel drops not measured.\n')
        log('HCI capture started with native passive monitor socket: ' + str(self.path))

    def poll(self):
        if self.sock is not None and self.out is not None:
            # Bounded batches keep the input exit poll responsive.
            for _ in range(64):
                try: frame = self.sock.recv(65541)
                except BlockingIOError: break
                record = monitor_record(frame, self.index, time.time_ns()//1000)
                if record is None: continue
                if self.out.tell() + len(record) > HCI_LIMIT:
                    log('HCI capture size limit reached'); self.stop(); return
                self.out.write(record)
                self.count += 1
                summary = summarize_hci(frame)
                if summary: log(summary)
            self.out.flush()
        if self.proc is None: return
        if self.proc.poll() is not None:
            log('btmon ended with exit=%s; see %s' % (self.proc.returncode, self.stderr_path))
            self.proc = None
        elif self.path.exists() and self.path.stat().st_size >= HCI_LIMIT:
            log('HCI capture size limit reached'); self.stop()

    def stop(self):
        sock, self.sock = self.sock, None
        out, self.out = self.out, None
        if sock is not None:
            try: sock.close()
            except OSError: pass
        if out is not None:
            try: out.close()
            except OSError as e: error('HCI file close warning: %s' % e)
            log('Native HCI capture stopped: %d packets' % self.count)
        proc, self.proc = self.proc, None
        if proc is None: return
        try:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try: proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill(); proc.wait(timeout=1)
            log('HCI capture stopped; exit=%s' % proc.returncode)
        except Exception as e:
            error('HCI capture cleanup warning: %s' % e)


# Classic mode defaults to errors only. Diagnostic modes opt in explicitly.
DIAGNOSTICS = False

def configure_logging(enabled=False):
    global DIAGNOSTICS
    DIAGNOSTICS = bool(enabled)

def log(msg, *, error=False):
    if not (error or DIAGNOSTICS):
        return
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open('a') as f:
        f.write('[%s] %s%s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), 'ERROR: ' if error else '', msg))


def error(msg):
    log(msg, error=True)

def begin_report(header):
    if DIAGNOSTICS:
        REP.write_text(header)

def report(section, value):
    if not DIAGNOSTICS:
        return
    with REP.open('a') as f:
        f.write('\n%s\n%s\n' % (section, value))


def main():
    parser = argparse.ArgumentParser(description='Switch2Bridge v0.4.3 protocol probe')
    parser.add_argument('--timeout', type=int, default=int(os.environ.get('S2B_TIMEOUT', '600')))
    parser.add_argument('--no-hci', action='store_true', help='disable optional HCI capture')
    parser.add_argument('--peer', default=KNOWN_PEER, help='Switch 2 Bluetooth address to track for cleanup')
    parser.add_argument('--recover-peer', action='store_true', help='explicitly disconnect configured pre-existing peer before registration')
    parser.add_argument('--keep-interval', action='store_true', help='leave kernel advertising interval unchanged for comparison')
    args = parser.parse_args()
    configure_logging(True)
    timeout = max(30, args.timeout)
    REP.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock_file = LOCK.open('a+')
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        msg = 'Another Switch2Bridge instance is still running; refusing duplicate launch.'
        log(msg); lock_file.close(); return 2
    REP.write_text('Switch2Bridge v%s discovery probe\nNot yet a working Switch 2 controller.\n' % VERSION)
    lock_file.seek(0); lock_file.truncate(); lock_file.write(str(os.getpid())); lock_file.flush()
    log('=== Switch2Bridge v%s started (timeout=%ss) ===' % (VERSION, timeout))

    try:
        import dbus, dbus.service
        from dbus.mainloop.glib import DBusGMainLoop
        from gi.repository import GLib
        from evdev import InputDevice
    except Exception as e:
        log('IMPORT ERROR: %s' % e); report('IMPORT ERROR', str(e)); return 1

    interval_ref = [None]
    def restore_interval():
        guard = interval_ref[0]
        return guard.restore() if guard is not None else True
    atexit.register(restore_interval)
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus(private=True)
    atexit.register(bus.close)
    root = bus.get_object('org.bluez', '/', introspect=False)
    managed = dbus.Interface(root, 'org.freedesktop.DBus.ObjectManager').GetManagedObjects(timeout=5)
    adapters = [str(p) for p, interfaces in managed.items() if 'org.bluez.Adapter1' in interfaces]
    if not adapters:
        raise RuntimeError('No BlueZ Adapter1 object found')
    adapter_path = sorted(adapters)[0]
    report('BLUEZ ADAPTER', adapter_path)
    interval_ref[0] = IntervalGuard(DEBUGFS / adapter_path.rsplit('/',1)[-1])
    tracker = PeerTracker(peer_path(adapter_path, args.peer), managed)
    log('Configured cleanup peer: %s initial_connected=%s' % (tracker.path, tracker.initial))
    adapter = bus.get_object('org.bluez', adapter_path, introspect=False)
    gatt_manager = dbus.Interface(adapter, 'org.bluez.GattManager1')
    adv_manager = dbus.Interface(adapter, 'org.bluez.LEAdvertisingManager1')

    GATT_SERVICE = 'org.bluez.GattService1'
    GATT_CHAR = 'org.bluez.GattCharacteristic1'
    GATT_DESC = 'org.bluez.GattDescriptor1'
    objects = []
    def arr(value):
        return dbus.Array([dbus.Byte(x) for x in value], signature='y')

    class Attr(dbus.service.Object):
        def __init__(self, path, interface, props):
            self.path, self.interface, self.props = path, interface, props
            super().__init__(bus, path)
        @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}')
        def GetAll(self, interface):
            return self.props if interface == self.interface else dbus.Dictionary({}, signature='sv')
        @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='ss', out_signature='v')
        def Get(self, interface, key):
            if interface != self.interface or key not in self.props:
                raise dbus.exceptions.DBusException('Unknown property', name='org.freedesktop.DBus.Error.UnknownProperty')
            return self.props[key]

    class Application(dbus.service.Object):
        def __init__(self):
            super().__init__(bus, APP)
        @dbus.service.method('org.freedesktop.DBus.ObjectManager', out_signature='a{oa{sa{sv}}}')
        def GetManagedObjects(self):
            log('BlueZ requested GATT object tree (%d application attributes)' % len(objects))
            return dbus.Dictionary({dbus.ObjectPath(o.path): dbus.Dictionary(
                {o.interface: o.props}, signature='sa{sv}') for o in objects}, signature='oa{sa{sv}}')

    class ValueAttr(Attr):
        def __init__(self, path, interface, props, name):
            self.name = name
            self.value = b''
            super().__init__(path, interface, props)
        def read(self, options):
            offset = int(options.get('offset',0))
            log('%s read offset=%d mtu=%s peer=%s' % (self.name,offset,options.get('mtu','?'),options.get('device','?')))
            return arr(self.value[offset:])
        def write(self, value, options):
            payload = bytes(value)
            # Do not execute firmware, audio, pairing, or rumble commands.
            self.value = payload[:512]
            log('%s write: %d bytes hex=%s peer=%s' % (self.name,len(payload),payload[:512].hex(),options.get('device','?')))
            if self.name in ('command','vib_command','audio_command'):
                h = decode_header(payload)
                if h:
                    log('Command 0x%02x transport=0x%02x sub=0x%02x declared=%d actual=%d (capture only)' % h)

    class Characteristic(ValueAttr):
        @dbus.service.method(GATT_CHAR, in_signature='a{sv}', out_signature='ay')
        def ReadValue(self, options): return self.read(options)
        @dbus.service.method(GATT_CHAR, in_signature='aya{sv}', out_signature='')
        def WriteValue(self, value, options): self.write(value, options)
        @dbus.service.method(GATT_CHAR, in_signature='', out_signature='')
        def StartNotify(self): log('%s notifications enabled' % self.name)
        @dbus.service.method(GATT_CHAR, in_signature='', out_signature='')
        def StopNotify(self): log('%s notifications disabled' % self.name)

    class Descriptor(ValueAttr):
        @dbus.service.method(GATT_DESC, in_signature='a{sv}', out_signature='ay')
        def ReadValue(self, options): return self.read(options)
        @dbus.service.method(GATT_DESC, in_signature='aya{sv}', out_signature='')
        def WriteValue(self, value, options): self.write(value, options)

    app_obj = Application()
    profile_lines = []
    for i, (service_uuid, chars) in enumerate(SERVICES):
        sp = APP + '/service%02d' % i
        objects.append(Attr(sp, GATT_SERVICE, dbus.Dictionary({
            'UUID': dbus.String(service_uuid), 'Primary': dbus.Boolean(True),
            'Includes': dbus.Array([], signature='o')}, signature='sv')))
        profile_lines.append('Service ' + service_uuid)
        for j, (name, uuid, flags, expected_handle, desc) in enumerate(chars):
            cp = sp + '/char%02d' % j
            objects.append(Characteristic(cp, GATT_CHAR, dbus.Dictionary({
                'UUID': dbus.String(uuid), 'Service': dbus.ObjectPath(sp),
                'Flags': dbus.Array(flags.split(), signature='s')}, signature='sv'), name))
            profile_lines.append('  0x%04x reference | %s | %s | %s' % (expected_handle,name,uuid,flags))
            if desc:
                objects.append(Descriptor(cp+'/desc00', GATT_DESC, dbus.Dictionary({
                    'UUID': dbus.String(DESCRIPTORS[desc]), 'Characteristic': dbus.ObjectPath(cp),
                    'Flags': dbus.Array(['read','write'], signature='s')}, signature='sv'),name+'/'+desc))
                profile_lines.append('    vendor descriptor '+DESCRIPTORS[desc])
    # BlueZ automatically creates the CCCD for notify characteristics.
    report('PROTOCOL PROFILE', '\n'.join(profile_lines))
    report('HANDLE LIMITATION', 'Reference handles are listed above; BlueZ allocates actual handles and built-in GAP/GATT attributes. Exact handle parity is not guaranteed. Inspect ATT discovery in the HCI trace.')

    class Advertisement(dbus.service.Object):
        def __init__(self): super().__init__(bus, AD_PATH)
        @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}')
        def GetAll(self, interface):
            if interface != 'org.bluez.LEAdvertisement1':
                return dbus.Dictionary({}, signature='sv')
            # BlueZ 5.82 puts LocalName in scan response. Per-advertisement
            # Discoverable adds flags; with the adapter not globally discoverable,
            # its set_flags() adds BR/EDR-not-supported, targeting 0x06.
            return dbus.Dictionary({
                'Type': dbus.String('peripheral'),
                'Discoverable': dbus.Boolean(True),
                'LocalName': dbus.String('Pro Controller'),
                'ManufacturerData': dbus.Dictionary({dbus.UInt16(COMPANY_ID): arr(MFG)}, signature='qv'),
            }, signature='sv')
        @dbus.service.method('org.bluez.LEAdvertisement1', in_signature='', out_signature='')
        def Release(self): log('BlueZ released advertisement')

    adv_obj = Advertisement()
    loop = GLib.MainLoop()
    state = {'app': False, 'adv': False, 'done': False, 'start': time.monotonic(), 'adv_attempt': 0, 'failed': False}
    report('INTERVAL MODE', 'Keep original' if args.keep_interval else 'Temporary adapter-wide debugfs change (20–40 ms); restored on normal exit')
    report('IMPLEMENTATION STATUS', 'Discovery profile only. No command responses, pairing, key injection, input reports, firmware, audio, rumble or wake implemented.')
    report('ADVERTISING TARGET', EXPECTED_ADV.hex(' ') + '\n31 bytes, name in scan response. Actual transmission requires capture verification.')
    log('Intended legacy ADV: '+EXPECTED_ADV.hex(' '))
    adapter_props = managed[dbus.ObjectPath(adapter_path)]['org.bluez.Adapter1']
    log('Adapter state: address type=%s discoverable=%s powered=%s' % (adapter_props.get('AddressType'),adapter_props.get('Discoverable'),adapter_props.get('Powered')))
    if adapter_props.get('Discoverable'):
        log('WARNING: adapter globally discoverable; actual flags may differ from 0x06')
    capture = HCICapture()
    log('Session capture ID: ' + capture.run_id)
    if not args.no_hci:
        capture.start(adapter_path)
    else:
        report('HCI CAPTURE','Disabled via --no-hci')
    manager = dbus.Interface(root, 'org.freedesktop.DBus.ObjectManager')
    def snapshot():
        return manager.GetManagedObjects(timeout=2)

    def disconnect_peer(reason):
        log('Disconnecting configured Switch 2 peer (%s): %s' % (reason, tracker.path))
        try:
            peer = bus.get_object('org.bluez', tracker.path, introspect=False)
            dbus.Interface(peer, 'org.bluez.Device1').Disconnect(timeout=3)
            log('Disconnect request completed for ' + tracker.path)
        except Exception as e:
            log('Disconnect warning: %s' % e)
        try:
            now_connected = tracker.connected(snapshot())
            log('Peer connected after disconnect=%s' % now_connected)
            if not now_connected: tracker.observe(tracker.path, False)
            else: report('PEER CLEANUP WARNING', 'Peer remains connected; run bluetoothctl disconnect ' + args.peer)
            return not now_connected
        except Exception as e:
            log('Peer disconnect verification unavailable: %s' % e)
            return False

    def connection_event(interface, changed, invalidated, path=None):
        if interface == 'org.bluez.Device1' and 'Connected' in changed:
            log('Device link %s: %s' % ('connected' if changed['Connected'] else 'disconnected',path))
            tracker.observe(path, bool(changed['Connected']))
        if interface == 'org.bluez.Device1' and 'ServicesResolved' in changed:
            log('Device services resolved=%s: %s' % (bool(changed['ServicesResolved']),path))
    def added(path, interfaces):
        if 'org.bluez.Device1' in interfaces:
            log('BlueZ device added: %s connected=%s' % (path,interfaces['org.bluez.Device1'].get('Connected',False)))
            if 'Connected' in interfaces['org.bluez.Device1']:
                tracker.observe(path, bool(interfaces['org.bluez.Device1']['Connected']))
    bus.add_signal_receiver(connection_event, signal_name='PropertiesChanged', dbus_interface='org.freedesktop.DBus.Properties',
                            bus_name='org.bluez', path_keyword='path')
    bus.add_signal_receiver(added, signal_name='InterfacesAdded', dbus_interface='org.freedesktop.DBus.ObjectManager',
                            bus_name='org.bluez')

    def cleanup():
        if state['done']: return
        state['done'] = True
        if state['adv']:
            try: adv_manager.UnregisterAdvertisement(dbus.ObjectPath(AD_PATH), timeout=3); log('Advertisement unregistered')
            except Exception as e: log('Advertisement cleanup warning: %s' % e)
        # Advertising is stopped first to prevent another incoming connection.
        # Snapshot also catches connected peers whose signals were still queued.
        if tracker.armed:
            try: tracker.reconcile(snapshot())
            except Exception as e: log('Final peer snapshot warning: %s' % e)
            if tracker.owned: disconnect_peer('session cleanup')
            elif tracker.initial: log('Preserving pre-existing peer connection (not owned by this session)')
        if state['app']:
            try: gatt_manager.UnregisterApplication(dbus.ObjectPath(APP), timeout=3); log('GATT app unregistered')
            except Exception as e: log('GATT cleanup warning: %s' % e)
        try: capture.poll()
        except OSError as e: log('Final HCI poll warning: %s' % e)
        capture.stop()
        loop.quit()

    def fail(stage, error):
        state['failed'] = True
        msg = '%s failed: %s: %s' % (stage, type(error).__name__, error)
        log(msg); report(stage, msg); cleanup(); return False

    def adv_ok():
        if state['done']: return False
        state['adv'] = True
        log('PASS: BlueZ accepted discovery advertisement (not over-air verification)')
        report('ADVERTISEMENT REGISTRATION', 'PASS: 26-byte manufacturer record requested; actual flags/packet and connection unverified')
        report('TEST RESULT', 'PASS: Switch 2-shaped BLE GATT scaffold registered; protocol handshake is not implemented.')
        return False

    def adv_error(error, attempt):
        msg = 'RegisterAdvertisement attempt %d/4 failed: %s: %s' % (attempt, type(error).__name__, error)
        log(msg); report('ADVERTISEMENT RETRY', msg)
        if attempt < 4 and not state['done']:
            delay = attempt * 1500
            log('Retrying advertisement registration in %.1fs' % (delay / 1000.0))
            GLib.timeout_add(delay, register_adv)
        else: fail('RegisterAdvertisement', error)
        return False

    def register_adv():
        if state['done']: return False
        state['adv_attempt'] += 1
        attempt = state['adv_attempt']
        if not tracker.armed:
            try:
                tracker.initial = tracker.connected(snapshot())
            except Exception as e:
                log('Pre-advertising peer snapshot warning; preserving existing peer: %s' % e)
                tracker.initial = True
            if args.keep_interval:
                log('Kernel interval unchanged by --keep-interval')
                report('FAST INTERVAL', 'Disabled by --keep-interval')
            else:
                try:
                    adv_props = snapshot().get(adapter_path, {}).get('org.bluez.LEAdvertisingManager1', {})
                    active = adv_props.get('ActiveInstances')
                    if active is None:
                        active = dbus.Interface(adapter, 'org.freedesktop.DBus.Properties').Get(
                            'org.bluez.LEAdvertisingManager1', 'ActiveInstances', timeout=2)
                    if int(active) != 0:
                        raise RuntimeError('Other advertising instances active (%s); refusing adapter-wide interval change' % active)
                    interval_ref[0].apply()
                except Exception as e:
                    return fail('Fast advertising interval', e)
            tracker.armed = True
        log('RegisterAdvertisement attempt %d/4' % attempt)
        adv_manager.RegisterAdvertisement(dbus.ObjectPath(AD_PATH), dbus.Dictionary({}, signature='sv'),
            timeout=8, reply_handler=lambda: GLib.idle_add(adv_ok),
            error_handler=lambda e: GLib.idle_add(adv_error, e, attempt))
        return False

    def app_ok():
        if state['done']: return False
        state['app'] = True
        log('PASS: RegisterApplication succeeded')
        report('GATT REGISTRATION', 'PASS: RegisterApplication succeeded')
        GLib.idle_add(register_adv)
        return False

    def begin():
        if state['done']: return False
        if tracker.initial:
            if args.recover_peer:
                if not disconnect_peer('explicit startup recovery'):
                    return fail('Peer recovery', RuntimeError('Peer disconnect not verified'))
            else:
                log('Pre-existing Switch 2 connection preserved. If advertisement fails, disconnect using bluetoothctl or launch with --recover-peer.')
                report('PRE-EXISTING PEER', 'To clear an old v0.4.1 connection: bluetoothctl disconnect ' + args.peer)
        log('Starting asynchronous RegisterApplication')
        gatt_manager.RegisterApplication(dbus.ObjectPath(APP), dbus.Dictionary({}, signature='sv'),
            timeout=8, reply_handler=lambda: GLib.idle_add(app_ok),
            error_handler=lambda e: GLib.idle_add(fail, 'RegisterApplication', e))
        return False

    # Confirmed RG40XX-H event mapping from the user's evtest session.
    try:
        device = InputDevice('/dev/input/event1')
        os.set_blocking(device.fd, False)
        fn, start, select, goto = 312, 311, 310, 354
        pressed, since, announced, held_combo = set(), [None], [False], [None]
        names = {fn: 'FUNCTION/BTN_TL2', start: 'START/BTN_TR', select: 'SELECT/BTN_TL', goto: 'KEY_GOTO'}
        log('Input listener active on /dev/input/event1; Function=312 Start=311 Select=310; hold=1.5s')
        report('EXIT HOTKEY', 'Hold Function+Start (312+311) continuously for 1.5s. KEY_GOTO=354 is diagnostic only.')
        def input_poll():
            if state['done']: return False
            try:
                for _ in range(128):
                    event = device.read_one()
                    if event is None: break
                    if event.type == 1 and event.code in names:
                        if event.value == 1:
                            pressed.add(event.code); log('Input press: %s code=%d down=%s' % (names[event.code], event.code, sorted(pressed)))
                        elif event.value == 0:
                            pressed.discard(event.code); log('Input release: %s code=%d down=%s' % (names[event.code], event.code, sorted(pressed)))
                        elif event.value == 2: log('Input repeat: %s code=%d' % (names[event.code], event.code))
            except BlockingIOError: pass
            except OSError as e:
                log('Input read error: %s: %s; stopping safely' % (type(e).__name__, e)); cleanup(); return False
            active = exit_combo(pressed)
            now = time.monotonic()
            if active:
                if since[0] is None or held_combo[0] != active:
                    since[0] = now; announced[0] = False; held_combo[0] = active
                    log('Exit combination detected: %s; hold for 1.5s' % active)
                elif not announced[0] and now - since[0] >= 1.5:
                    announced[0] = True; log('Physical exit hotkey confirmed; cleaning up BLE registrations'); cleanup(); return False
            else:
                since[0] = None; announced[0] = False; held_combo[0] = None
            return True
        GLib.timeout_add(20, input_poll)
    except Exception as e:
        log('Input hotkey unavailable: %s; aborting rather than starting without exit controls' % e); report('EXIT HOTKEY ERROR', str(e))
        if 'device' in locals(): device.close()
        capture.stop(); bus.close(); lock_file.close(); return 1

    def timer():
        if state['done']: return False
        try: capture.poll()
        except OSError as e: log('HCI capture poll warning: %s' % e); capture.stop()
        if time.monotonic() - state['start'] >= timeout:
            log('%d-second safety timeout' % timeout); cleanup(); return False
        return True

    GLib.timeout_add(50, timer)
    GLib.idle_add(begin)
    signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(cleanup))
    signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(cleanup))
    try: loop.run()
    finally:
        cleanup()
        if device:
            try: device.close()
            except Exception: pass
    atexit.unregister(bus.close)
    try:
        bus.close()
    finally:
        if not restore_interval(): state['failed'] = True
    atexit.unregister(restore_interval)
    report('TEST END', 'Cleanup attempted; private D-Bus connection closed.')
    log('=== Switch2Bridge v%s stopped ===' % VERSION)
    try: fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN); lock_file.close()
    except Exception: pass
    return int(state['failed'])


if __name__ == '__main__':
    try: sys.exit(main())
    except Exception as e:
        log('FATAL: %s: %s' % (type(e).__name__, e)); log(traceback.format_exc())
        report('FATAL', '%s: %s' % (type(e).__name__, e)); sys.exit(1)
