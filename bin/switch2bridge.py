#!/usr/bin/env python3
"""Knulli2Switch 0.6.4: experimental Classic HID Pro Controller backend."""
import argparse, copy, errno, fcntl, json, os, signal, socket, struct, sys, time, traceback
from pathlib import Path
import ble_probe as base
from nuxproto.controller import ControllerTypes
from nuxproto.protocol import ControllerProtocol
from nuxproto.input import InputParser, DIRECT_INPUT_IDLE_PACKET

VERSION='0.6.4'
PROFILE='/com/switch2bridge/classic/profile'
AGENT='/com/switch2bridge/classic/agent'
PROFILE_UUID='00001000-0000-1000-8000-00805f9b34fb'
DEVICE='org.bluez.Device1'
ADAPTER='org.bluez.Adapter1'
PROPS='org.freedesktop.DBus.Properties'
KNOWN=base.KNOWN_PEER
MAPPING=Path('/userdata/system/knulli2switch/input-map.json')
# Physical RG40XX H key labels confirmed by the user's ordered evtest.
# Linux BTN_* names on this driver do not match the physical legends.
DEFAULT_KEYS={'304':'A','305':'B','306':'Y','307':'X','308':'L','309':'R',
              '310':'MINUS','311':'PLUS','314':'ZL','315':'ZR',
              '313':'L_STICK_PRESS','316':'R_STICK_PRESS'}
STICK_PRESS_KEYS={'L_STICK_PRESS':'L_STICK','R_STICK_PRESS':'R_STICK'}
DEFAULT_AXES={'2':['L_STICK','X_VALUE',1],'5':['L_STICK','Y_VALUE',-1],
              '3':['R_STICK','X_VALUE',1],'4':['R_STICK','Y_VALUE',-1]}

def load_mapping(path):
    if not path.exists(): return {'keys':DEFAULT_KEYS,'axes':DEFAULT_AXES}
    data=json.loads(path.read_text())
    for k,v in data['keys'].items():
        int(k)
        if v not in STICK_PRESS_KEYS and (v not in DIRECT_INPUT_IDLE_PACKET or isinstance(DIRECT_INPUT_IDLE_PACKET[v],dict)):
            raise ValueError('Invalid button mapping: '+str(v))
    for k,(stick,axis,sign) in data['axes'].items():
        int(k)
        if stick not in ('L_STICK','R_STICK') or axis not in ('X_VALUE','Y_VALUE') or sign not in (-1,1):
            raise ValueError('Invalid axis mapping')
    return data

HOME_CHORD={310,311}

def direct_input(pressed, axes, mapping, auto_lr=False, home_latched=False):
    data=copy.deepcopy(DIRECT_INPUT_IDLE_PACKET)
    # Fn+Start takes precedence over HOME. Do not send Plus/Minus during
    # either chord, or after a HOME chord until both buttons are released.
    exiting=bool(base.exit_combo(pressed))
    home=HOME_CHORD.issubset(pressed) and not exiting
    allowed=pressed - ({310,311,312} if exiting or home or home_latched else {312})
    for code in allowed:
        key=mapping['keys'].get(str(code))
        if key in STICK_PRESS_KEYS: data[STICK_PRESS_KEYS[key]]['PRESSED']=True
        elif key: data[key]=True
    for code, (stick, axis, sign) in mapping['axes'].items():
        data[stick][axis]=max(-100,min(100,round(axes.get(int(code),0)*sign*100/4096)))
    x,y=axes.get(16,0),axes.get(17,0)
    data['DPAD_LEFT'],data['DPAD_RIGHT']=x<0,x>0
    data['DPAD_UP'],data['DPAD_DOWN']=y<0,y>0
    if home: data['HOME']=True
    if auto_lr: data['L']=data['R']=True
    return data

def make_report(protocol, parser, received, input_state):
    protocol.process_commands(received)
    # Apply even neutral input, so releases are never lost.
    if protocol.device_info_queried: parser.parse_controller_input(input_state)
    return protocol.get_report()

def class_write(index, value):
    # Same standard HCI Write Class of Device used by NUXBT, only for this adapter.
    with socket.socket(socket.AF_BLUETOOTH,socket.SOCK_RAW,socket.BTPROTO_HCI) as s:
        s.bind((index,))
        s.sendall(b'\x01\x24\x0c\x03'+int(value).to_bytes(3,'little'))

# Read-only HCI discovery diagnostics. No scan-parameter writes or resets.
DISCOVERY_READS=((0x0c19,'scan enable',1),(0x0c23,'class of device',3),
                 (0x0c14,'local name',248),(0x0c1d,'inquiry scan activity',4),
                 (0x0c1b,'page scan activity',4))

def decode_read_reply(packet,opcode):
    # Raw HCI socket packet: type, event, plen, numcmd, opcode, status, data.
    if len(packet)<7 or packet[:2]!=b'\x04\x0e' or packet[2]+3!=len(packet):
        return None
    if int.from_bytes(packet[4:6],'little')!=opcode:return None
    return packet[6],packet[7:]

def format_discovery_read(opcode,data):
    if opcode==0x0c19:return '0x%02x (%s)'%(data[0],{0:'neither scan',1:'inquiry scan',2:'page scan',3:'inquiry + page scan'}.get(data[0],'unknown'))
    if opcode==0x0c23:return '0x%06x'%int.from_bytes(data,'little')
    if opcode==0x0c14:return repr(data.split(b'\0',1)[0].decode('utf-8','replace'))
    interval,window=struct.unpack('<HH',data)
    return 'interval %.3f ms, window %.3f ms'%(interval*.625,window*.625)

def read_discovery(index,stop,log,report):
    results=[]
    for opcode,label,length in DISCOVERY_READS:
        if stop[0]:break
        try:
            with socket.socket(getattr(socket,'AF_BLUETOOTH',31),socket.SOCK_RAW,getattr(socket,'BTPROTO_HCI',1)) as sock:
                sock.bind((index,))
                # Linux struct hci_filter, HCI_EVENT_PKT and EVT_CMD_COMPLETE only.
                sock.setsockopt(0,2,struct.pack('=IIIH2x',1<<4,1<<14,0,opcode))
                sock.settimeout(.35)
                sock.sendall(b'\x01'+struct.pack('<HB',opcode,0))
                deadline=time.monotonic()+.35
                while not stop[0]:
                    remaining=deadline-time.monotonic()
                    if remaining<=0:raise TimeoutError('no matching HCI completion')
                    sock.settimeout(remaining)
                    answer=decode_read_reply(sock.recv(260),opcode)
                    if answer is None:continue
                    status,data=answer
                    if status:raise RuntimeError('controller status 0x%02x'%status)
                    if len(data)!=length:raise ValueError('unexpected reply length %d'%len(data))
                    value=format_discovery_read(opcode,data)
                    results.append(label+': '+value)
                    log('HCI readback '+label+': '+value)
                    break
        except (OSError,ValueError,RuntimeError) as exc:
            value=label+': unavailable ('+str(exc)+')'
            results.append(value);log('HCI readback '+value)
    if results:report('CLASSIC DISCOVERY READBACK','\n'.join(results))

def listener(address, psm):
    s=socket.socket(socket.AF_BLUETOOTH,socket.SOCK_SEQPACKET,socket.BTPROTO_L2CAP)
    try:
        s.bind((address,psm)); s.listen(1); s.setblocking(False)
        return s
    except Exception:
        s.close(); raise

LINK_ERRNOS={errno.ECONNRESET,errno.ECONNABORTED,errno.ENOTCONN,errno.EPIPE,
             errno.ETIMEDOUT,errno.ESHUTDOWN,errno.EHOSTDOWN,errno.EHOSTUNREACH}

class HIDSession:
    """One console link. Disconnects must not terminate the local application."""
    def __init__(self):
        self.connections={}
        self.reset()

    def reset(self):
        for conn in self.connections.values():
            try:conn.close()
            except OSError:pass
        self.connections.clear()
        self.peer=None; self.first_at=None
        self.protocol=None;self.parser=None
        self.auto_at=None;self.last_sent=0
        self.ready=False;self.pending_ack=None
        self.home_latched=False

    def add(self,psm,conn,remote,now):
        if self.peer is not None and self.peer!=remote:raise ValueError('Different peer')
        if psm in self.connections:raise ValueError('Duplicate channel')
        if self.first_at is None:self.first_at=now
        self.peer=remote;self.connections[psm]=conn

    def lost(self,reason,log,report):
        log('HID link ended: '+str(reason)+'; returning to discovery, local exit remains active')
        report('HID LINK ENDED',str(reason)+'; waiting for reconnection or physical exit.')
        self.reset()

    def service(self,now,address,pressed,axes,mapping,no_auto_lr,log,report):
        if len(self.connections)==1 and now-self.first_at>=10:
            self.lost('second HID channel did not arrive within 10 seconds',log,report)
            return
        if len(self.connections)!=2:return
        # Observe the chord on every service tick, not only outgoing reports.
        if HOME_CHORD.issubset(pressed) and not base.exit_combo(pressed):
            self.home_latched=True
        elif not HOME_CHORD.intersection(pressed):
            self.home_latched=False
        try:
            self._service(now,address,pressed,axes,mapping,no_auto_lr,log,report)
        except ConnectionError as e:
            self.lost(e,log,report)
        except OSError as e:
            if e.errno not in LINK_ERRNOS:raise
            self.lost(e,log,report)

    def _service(self,now,address,pressed,axes,mapping,no_auto_lr,log,report):
        if self.protocol is None:
            self.protocol=ControllerProtocol(ControllerTypes.PRO_CONTROLLER,address)
            self.parser=InputParser(self.protocol)
            log('Both HID channels connected; starting Nintendo initialization')
            report('HID CONNECTION','Both channels accepted: '+self.peer)
        # Interrupt input/output; drain bounded one report at a time.
        conn=self.connections[19]
        reply=None
        if self.pending_ack is not None:
            try:conn.send(self.pending_ack);self.pending_ack=None
            except BlockingIOError:pass
            if self.pending_ack is not None:
                return
        try:
            reply=conn.recv(1024)
            if not reply: raise ConnectionError('HID interrupt channel closed')
        except BlockingIOError: pass
        # A rumble-only report isn't a subcommand.
        if reply and len(reply)>=2 and reply[1]!=0x10:
            log('HID RX '+reply[:96].hex(' '))
        # Send one reply per received command and periodic input.
        if reply or now-self.last_sent >= (1/60 if self.ready else 1/15):
            pulse=self.auto_at is not None and self.auto_at<=now<self.auto_at+.35 and not no_auto_lr
            state=direct_input(pressed,axes,mapping,pulse,self.home_latched)
            # NUXBT parser expects 50-byte requests; leave short messages as-is.
            out=make_report(self.protocol,self.parser,reply if reply and reply[1:2]==b'\x01' else None,state)
            if reply and out[1]==0x21: log('HID ACK subcommand=0x%02x'%out[15])
            try:
                conn.send(out);self.last_sent=now
            except BlockingIOError:
                if out[1]==0x21: self.pending_ack=out;log('Subcommand ACK queued for retry')
            if not self.ready and self.protocol.vibration_enabled and self.protocol.player_number:
                self.ready=True;self.auto_at=now+.25
                log('Controller initialization reached player lights + vibration; automatic L+R pulse scheduled')
                report('PROTOCOL STATUS','Player lights + vibration initialized; screen recognition not yet verified.')
        # Control channel: consume any traffic and acknowledge HID control transactions.
        try:
            ctl=self.connections[17].recv(1024)
            if not ctl: raise ConnectionError('HID control channel closed')
            log('HID CTRL RX '+ctl[:32].hex(' '))
            if ctl[0]>>4 in (4,5,7,9): self.connections[17].send(b'\x00')
        except BlockingIOError: pass

def should_log(message,debug=False):
    return debug or not str(message).startswith(('Input press code=', 'Input release code=', 'HID RX ', 'HID ACK subcommand=', 'HID CTRL RX '))

def main():
    ap=argparse.ArgumentParser(description='Knulli2Switch 0.6.4 Classic HID experimental')
    ap.add_argument('--timeout',type=int,default=0,help='optional session timeout in seconds (0 = unlimited)')
    ap.add_argument('--peer',default=KNOWN,help='explicit console Bluetooth address')
    ap.add_argument('--no-hci',action='store_true',help='disable HCI capture (default)')
    ap.add_argument('--hci',action='store_true',help='enable binary HCI capture')
    ap.add_argument('--verbose',action='store_true',help='log session lifecycle, pairing and diagnostics')
    ap.add_argument('--debug',action='store_true',help='verbose logging plus button events and HID packet details')
    ap.add_argument('--no-readback',action='store_true',help='skip read-only HCI discovery checks')
    ap.add_argument('--no-auto-lr',action='store_true',help='disable initial L+R pulse')
    args=ap.parse_args()
    base.configure_logging(args.verbose or args.debug or args.hci)
    if args.timeout<0:ap.error('--timeout cannot be negative')
    base.LOG.parent.mkdir(parents=True,exist_ok=True)
    base.LOCK.parent.mkdir(parents=True,exist_ok=True)
    inherited=os.environ.get('S2B_LOCK_FD')
    if inherited is not None:
        fd=int(inherited)
        if os.fstat(fd).st_ino != base.LOCK.stat().st_ino or os.fstat(fd).st_dev != base.LOCK.stat().st_dev:
            raise RuntimeError('Invalid supervisor lock')
        lock=os.fdopen(os.dup(fd),'a+')
    else:
        lock=base.LOCK.open('a+')
    try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: base.error('Another Knulli2Switch instance is running'); lock.close();return 2
    base.begin_report('Knulli2Switch 0.6.4 Classic HID experimental\n')
    def log(message):
        if should_log(message,args.debug):
            base.log(message)
    report=base.report
    log('=== Knulli2Switch v0.6.4 Classic HID started ===')
    started=time.monotonic()
    deadline=started+max(30,args.timeout) if args.timeout else None
    stop=[False]
    signal.signal(signal.SIGTERM,lambda *_:stop.__setitem__(0,True))
    signal.signal(signal.SIGINT,lambda *_:stop.__setitem__(0,True))
    capture=base.HCICapture()
    bus=None; dev=None; adapter=None; original={}; changed={}; sockets={}; session=HIDSession()
    profile_registered=agent_registered=False
    class_original=None; class_attempted=False
    manager=agent_manager=None; own_peer=None
    path=None; index=None; result=0
    try:
        import dbus,dbus.service
        from dbus.mainloop.glib import DBusGMainLoop
        from gi.repository import GLib
        from evdev import InputDevice
        DBusGMainLoop(set_as_default=True)
        bus=dbus.SystemBus(private=True)
        root=bus.get_object('org.bluez','/',introspect=False)
        om=dbus.Interface(root,'org.freedesktop.DBus.ObjectManager')
        def snapshot(): return om.GetManagedObjects(timeout=2)
        managed=snapshot()
        paths=sorted(str(p) for p,ifs in managed.items() if ADAPTER in ifs)
        if not paths: raise RuntimeError('No BlueZ adapter; confirm Bluetooth is enabled in KNULLI')
        path=paths[0]; index=int(path.rsplit('hci',1)[1])
        original=dict(managed[path][ADAPTER])
        address=str(original['Address'])
        expected=base.peer_path(path,args.peer)
        preexisting={str(p) for p,ifs in managed.items() if ifs.get(DEVICE,{}).get('Connected')}
        log('BlueZ adapter %s %s class=0x%06x; powered=%s' % (path,address,int(original['Class']),original['Powered']))
        if not original['Powered']: raise RuntimeError('Adapter is powered off; enable Bluetooth in KNULLI first')
        if preexisting: raise RuntimeError('Existing Bluetooth connection(s); disconnect them before Classic HID test: '+str(sorted(preexisting)))
        obj=bus.get_object('org.bluez',path,introspect=False)
        adapter=dbus.Interface(obj,PROPS)
        bluez=bus.get_object('org.bluez','/org/bluez',introspect=False)
        manager=dbus.Interface(bluez,'org.bluez.ProfileManager1')
        agent_manager=dbus.Interface(bluez,'org.bluez.AgentManager1')
        dev=InputDevice('/dev/input/event1');os.set_blocking(dev.fd,False)
        mapping=load_mapping(MAPPING)
        report('INPUT MAP',json.dumps(mapping,indent=2))
        log('Input active: Fn+Start (1.5s) exits; Select+Start sends HOME')
        if args.hci and not args.no_hci: capture.start(path)
        else: log('HCI capture disabled; use --hci when packet diagnostics are needed')
        # Bind before changing adapter policy. Do not restart bluetoothd on conflict.
        for psm in (17,19):
            try:sockets[psm]=listener(address,psm)
            except OSError as e:raise OSError(e.errno, 'HID PSM 0x%04x: %s'%(psm,e)) from e
            log('Classic HID listening on PSM 0x%04x' % psm)
        def permitted(device_path):
            p=str(device_path)
            if p==expected: return True
            if not p.startswith(path+'/dev_'): return False
            try:
                info=snapshot().get(p,{}).get(DEVICE,{})
                return str(info.get('Name','')) in ('Nintendo Switch','Nintendo Switch 2')
            except Exception: return False
        def approve(p):
            if stop[0] or not permitted(p):
                log('Pairing rejected for unrecognized peer '+str(p))
                raise dbus.exceptions.DBusException('Peer not configured as Nintendo Switch',name='org.bluez.Error.Rejected')
            log('Pairing authorization accepted for '+str(p))
        class Agent(dbus.service.Object):
            @dbus.service.method('org.bluez.Agent1',in_signature='',out_signature='')
            def Release(self): log('Agent released')
            @dbus.service.method('org.bluez.Agent1',in_signature='o',out_signature='s')
            def RequestPinCode(self,p): approve(p);return '0000'
            @dbus.service.method('org.bluez.Agent1',in_signature='o',out_signature='u')
            def RequestPasskey(self,p): approve(p);return dbus.UInt32(0)
            @dbus.service.method('org.bluez.Agent1',in_signature='ou',out_signature='')
            def RequestConfirmation(self,p,k): approve(p)
            @dbus.service.method('org.bluez.Agent1',in_signature='o',out_signature='')
            def RequestAuthorization(self,p): approve(p)
            @dbus.service.method('org.bluez.Agent1',in_signature='os',out_signature='')
            def AuthorizeService(self,p,uuid):
                approve(p)
                if str(uuid).lower() not in (PROFILE_UUID,'00001124-0000-1000-8000-00805f9b34fb'):
                    raise dbus.exceptions.DBusException('Non-HID service rejected',name='org.bluez.Error.Rejected')
            @dbus.service.method('org.bluez.Agent1',in_signature='ouq',out_signature='')
            def DisplayPasskey(self,p,key,entered): log('DisplayPasskey for '+str(p))
            @dbus.service.method('org.bluez.Agent1',in_signature='os',out_signature='')
            def DisplayPinCode(self,p,pin): log('DisplayPinCode for '+str(p))
            @dbus.service.method('org.bluez.Agent1',in_signature='',out_signature='')
            def Cancel(self): log('Pairing canceled')
        class Profile(dbus.service.Object):
            @dbus.service.method('org.bluez.Profile1',in_signature='',out_signature='')
            def Release(self): log('Profile released')
            @dbus.service.method('org.bluez.Profile1',in_signature='oha{sv}',out_signature='')
            def NewConnection(self,p,fd,properties):
                # Raw HID listeners own the data path; refuse unexpected transferred FDs.
                os.close(fd.take());log('Unexpected Profile1.NewConnection closed: '+str(p))
            @dbus.service.method('org.bluez.Profile1',in_signature='o',out_signature='')
            def RequestDisconnection(self,p): log('Profile disconnect request '+str(p))
        agent=Agent(bus,AGENT); profile=Profile(bus,PROFILE)
        agent_manager.RegisterAgent(dbus.ObjectPath(AGENT),'DisplayYesNo',timeout=3);agent_registered=True
        agent_manager.RequestDefaultAgent(dbus.ObjectPath(AGENT),timeout=3)
        log('Temporary restricted pairing agent registered')
        opts=dbus.Dictionary({'ServiceRecord':dbus.String((Path(__file__).parent/'nuxproto/switch-controller.xml').read_text()),
              'Role':dbus.String('server'),'RequireAuthentication':dbus.Boolean(False),
              'RequireAuthorization':dbus.Boolean(False),'AutoConnect':dbus.Boolean(True)},signature='sv')
        manager.RegisterProfile(dbus.ObjectPath(PROFILE),PROFILE_UUID,opts,timeout=3);profile_registered=True
        log('NUXBT SDP record registered')
        def setting(key,value):
            # Record before setting so cleanup can attempt rollback after a timeout.
            if original[key]!=value:
                changed[key]=value
                for attempt in range(12):
                    if stop[0]:raise InterruptedError('Exit requested during adapter setup')
                    try:
                        adapter.Set(ADAPTER,key,value,signature='ssv',timeout=3)
                        break
                    except dbus.exceptions.DBusException as e:
                        if e.get_dbus_name() not in ('org.bluez.Error.Busy','org.bluez.Error.InProgress','org.bluez.Error.NotReady') or attempt==11:raise
                        log('Adapter %s transient attempt %d: %s'%(key,attempt+1,e));time.sleep(.25)
                log('Adapter %s set to %s' % (key,value))
        setting('Alias',dbus.String('Pro Controller'))
        setting('PairableTimeout',dbus.UInt32(0))
        setting('DiscoverableTimeout',dbus.UInt32(0))
        setting('Pairable',dbus.Boolean(True))
        setting('Discoverable',dbus.Boolean(True))
        class_original=int(original['Class']);class_attempted=True
        class_write(index,0x002508)
        log('Requested Classic gamepad Class of Device 0x002508; inspect HCI')
        report('CLASSIC DISCOVERY','SDP registered; HID control 0x11 and interrupt 0x13 listening; temporary restricted agent active.')
        next_readback=time.monotonic()+.5; readbacks=0
        pressed=set();axes={};chord=None;chord_since=0
        context=GLib.MainContext.default()
        while not stop[0] and (deadline is None or time.monotonic()<deadline):
            now=time.monotonic()
            for _ in range(32):
                if not context.pending(): break
                context.iteration(False)
            for _ in range(128):
                try: ev=dev.read_one()
                except BlockingIOError: break
                if ev is None: break
                if ev.type==1:
                    if ev.value==1: pressed.add(ev.code);log('Input press code=%d' % ev.code)
                    elif ev.value==0: pressed.discard(ev.code);log('Input release code=%d' % ev.code)
                elif ev.type==3: axes[ev.code]=ev.value
            active=base.exit_combo(pressed)
            if active!=chord: chord=active;chord_since=now
            if chord and now-chord_since>=1.5:
                log('Physical exit hotkey confirmed: '+chord);break
            try:capture.poll()
            except OSError as e:base.error('HCI capture warning: '+str(e));capture.stop()
            if not args.no_readback and not session.connections and readbacks<(2 if args.debug else 1) and now>=next_readback:
                read_discovery(index,stop,log,report)
                readbacks+=1;next_readback=time.monotonic()+10
            for psm,s in list(sockets.items()):
                if psm in session.connections: continue
                try: conn,addr=s.accept()
                except BlockingIOError: continue
                except OSError as e:
                    if e.errno not in LINK_ERRNOS:raise
                    log('HID accept transient: '+str(e));continue
                remote=addr[0].upper();remote_path=base.peer_path(path,remote)
                if (session.peer and remote!=session.peer) or not permitted(remote_path):
                    log('HID channel rejected from '+remote);conn.close();continue
                try:conn.setblocking(False)
                except OSError as e:
                    conn.close()
                    if e.errno not in LINK_ERRNOS:raise
                    log('HID accept setup transient: '+str(e));continue
                own_peer=remote_path;session.add(psm,conn,remote,now)
                log('HID channel 0x%04x accepted from %s' % (psm,remote))
            session.service(now,address,pressed,axes,mapping,args.no_auto_lr,log,report)
            time.sleep(.0075)
        if not stop[0] and deadline is not None and time.monotonic()>=deadline: log('Safety timeout')
    except Exception as e:
        result=1; base.error('Classic backend error: '+str(e));base.error(traceback.format_exc());report('ERROR',str(e))
    finally:
        stop[0]=True
        # Close our listeners and channels first. Do not alter unrelated bonds or restart daemon.
        session.reset()
        for s in list(sockets.values()):
            try:s.close()
            except Exception:pass
        if own_peer and own_peer not in preexisting and bus:
            try:dbus.Interface(bus.get_object('org.bluez',own_peer,introspect=False),DEVICE).Disconnect(timeout=3)
            except Exception as e:log('Peer disconnect note: '+str(e))
        if profile_registered:
            try:manager.UnregisterProfile(dbus.ObjectPath(PROFILE),timeout=3);log('SDP profile unregistered')
            except Exception as e:base.error('Profile cleanup warning: '+str(e))
        if agent_registered:
            try:agent_manager.UnregisterAgent(dbus.ObjectPath(AGENT),timeout=3);log('Pairing agent unregistered')
            except Exception as e:base.error('Agent cleanup warning: '+str(e))
        if adapter:
            for key in ('Discoverable','Pairable','Alias','PairableTimeout','DiscoverableTimeout'):
                if key not in changed:continue
                try:
                    adapter.Set(ADAPTER,key,original[key],signature='ssv',timeout=3)
                    log('Restored adapter '+key)
                except Exception as e:base.error('RESTORE WARNING %s: %s'%(key,e));result=1
        if class_attempted:
            try:class_write(index,class_original);log('Requested original Class of Device restore 0x%06x'%class_original)
            except Exception as e:base.error('Class restore warning: '+str(e));result=1
        try:capture.poll()
        except Exception:pass
        capture.stop()
        if dev:
            try:dev.close()
            except Exception:pass
        if bus:
            try:bus.close()
            except Exception:pass
        lock.close();log('=== Knulli2Switch v0.6.4 stopped ===');report('TEST END','Cleanup attempted.')
    return result

if __name__=='__main__': sys.exit(main())
