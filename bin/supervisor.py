#!/usr/bin/env python3
"""KNULLI daemon swap with bounded startup, worker supervision, and rollback."""
import argparse, errno, fcntl, os, signal, subprocess, sys, time, traceback
from pathlib import Path
import ble_probe as base
import switch2bridge as worker
from screen import Backlight, probe_backlight

VERSION='0.6.4'
EXE='/usr/libexec/bluetooth/bluetoothd'
ORIGINAL=(EXE,'--noplugin=sixaxispair')
TEMP=(EXE,'--compat','--noplugin=*','--nodetach')
LEGACY_TEMP=(EXE,'--noplugin=sixaxispair,input','--nodetach')
DAEMONLOG=base.LOG.parent/'knulli2switch-daemon.log'
ADAPTER='org.bluez.Adapter1'
PROPS='org.freedesktop.DBus.Properties'
FIELDS=('Powered','Alias','PairableTimeout','DiscoverableTimeout','Pairable','Discoverable')

def proc_identity(pid):
    # /proc stat starts with pid (comm); remainder field 22 is starttime.
    try:
        root=Path('/proc')/str(pid)
        exe=os.readlink(root/'exe')
        args=tuple(x.decode() for x in (root/'cmdline').read_bytes().split(b'\0') if x)
        start=(root/'stat').read_text().rsplit(')',1)[1].split()[19]
        return (exe,args,start)
    except (OSError,IndexError,UnicodeError):return None

def exact_original(identity):
    return identity is not None and identity[0]==EXE and identity[1]==ORIGINAL

def probe_ports(address):
    opened=[]
    try:
        for psm in (17,19):
            try:opened.append(worker.listener(address,psm))
            except OSError as e:
                if e.errno==errno.EADDRINUSE:return False,psm
                raise
        return True,None
    finally:
        for s in opened:s.close()

class ExitMonitor:
    def __init__(self,dev):
        self.dev=dev;self.pressed=set();self.combo=None;self.since=0;self.requested=False
        self.key_snapshot=hasattr(dev,"active_keys");self.next_snapshot=0
    def poll(self):
        if self.requested:return True
        try:
            for _ in range(128):
                e=self.dev.read_one()
                if e is None:break
                if e.type==1:
                    if e.value==1:self.pressed.add(e.code)
                    elif e.value==0:self.pressed.discard(e.code)
        except BlockingIOError:pass
        except OSError as e:
            base.error('Supervisor input unavailable: '+str(e));self.requested=True;return True
        now=time.monotonic()
        # EVIOCGKEY readback recovers from missed press/release events.
        if self.key_snapshot and now>=self.next_snapshot:
            self.next_snapshot=now+.25
            try:self.pressed=set(self.dev.active_keys())
            except (OSError,AttributeError,TypeError) as e:
                self.key_snapshot=False;base.error('Supervisor key-state readback unavailable; using input events: '+str(e))
        combo=base.exit_combo(self.pressed)
        if combo!=self.combo:
            self.combo=combo;self.since=now
            if combo:base.log('Supervisor exit chord detected: '+combo)
        if combo and now-self.since>=1.5:
            self.requested=True;base.log('Supervisor exit hotkey confirmed: '+combo)
        return self.requested

class Bluez:
    def __init__(self,dbus):
        self.dbus=dbus;self.bus=dbus.SystemBus(private=True)
        self.control=dbus.Interface(self.bus.get_object('org.freedesktop.DBus','/org/freedesktop/DBus',introspect=False),'org.freedesktop.DBus')
    def owner(self):
        try:return int(self.control.GetConnectionUnixProcessID('org.bluez',timeout=2))
        except self.dbus.exceptions.DBusException as e:
            if e.get_dbus_name() in ('org.freedesktop.DBus.Error.NameHasNoOwner','org.freedesktop.DBus.Error.ServiceUnknown'):return None
            raise
    def snapshot(self):
        # Resolve unique bus name, not a well-known name that could autostart BlueZ.
        name=self.control.GetNameOwner('org.bluez',timeout=2)
        return self.dbus.Interface(self.bus.get_object(name,'/',introspect=False),'org.freedesktop.DBus.ObjectManager').GetManagedObjects(timeout=2)
    def set(self,path,key,value):
        name=self.control.GetNameOwner('org.bluez',timeout=2)
        p=self.dbus.Interface(self.bus.get_object(name,path,introspect=False),PROPS)
        p.Set(ADAPTER,key,value,signature='ssv',timeout=2)
    def close(self):self.bus.close()

def select_idle(managed):
    adapters=[(str(p),v[ADAPTER]) for p,v in managed.items() if ADAPTER in v]
    if len(adapters)!=1:raise RuntimeError('Expected exactly one Bluetooth adapter; no daemon restart performed')
    path,props=adapters[0]
    if not props.get('Powered'):raise RuntimeError('Bluetooth is powered off')
    if props.get('Discovering'):raise RuntimeError('Bluetooth scanning active; stop it first')
    if any(v.get('org.bluez.Device1',{}).get('Connected') for v in managed.values()):
        raise RuntimeError('Existing Bluetooth connection; disconnect it before testing')
    for interfaces in managed.values():
        if int(interfaces.get('org.bluez.LEAdvertisingManager1',{}).get('ActiveInstances',0)):
            raise RuntimeError('Other Bluetooth advertising active; stop it first')
    return path,dict(props)

TRANSIENT_DBUS={
    'org.bluez.Error.Busy','org.bluez.Error.InProgress','org.bluez.Error.NotReady',
    'org.freedesktop.DBus.Error.UnknownObject','org.freedesktop.DBus.Error.NoReply',
}
def transient(e):
    return getattr(e,'get_dbus_name',lambda:None)() in TRANSIENT_DBUS

def retry_transient(action,stage,canceled=lambda:False,seconds=15):
    until=time.monotonic()+seconds
    tries=0
    while True:
        if canceled():raise InterruptedError('Exit requested during '+stage)
        try:return action()
        except Exception as e:
            if not transient(e):raise
            tries+=1
            base.log('%s: transient attempt %d: %s'%(stage,tries,e))
            if time.monotonic()>=until:raise TimeoutError(stage+' remained busy') from e
            # Poll exit controls throughout the backoff.
            delay_end=time.monotonic()+.5
            while time.monotonic()<delay_end:
                if canceled():raise InterruptedError('Exit requested during '+stage)
                time.sleep(.05)

def settle_adapter(canceled,seconds=.5):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        if canceled():raise InterruptedError('Exit requested')
        time.sleep(.05)

def ensure_powered(bluez,path,address,dbus,canceled=lambda:False):
    """BlueZ may expose Adapter1 while its initial management power command is pending."""
    next_attempt=[0.0]
    def attempt():
        props=bluez.snapshot().get(path,{}).get(ADAPTER)
        if props is None:return False
        if str(props['Address'])!=str(address):raise RuntimeError('Adapter address changed')
        if props.get('Powered'):return True
        now=time.monotonic()
        if now<next_attempt[0]:return False
        next_attempt[0]=now+.5
        bluez.set(path,'Powered',dbus.Boolean(True))
        # Wait for readback, not merely a successful Set reply.
        return bool(bluez.snapshot().get(path,{}).get(ADAPTER,{}).get('Powered'))
    base.log('Waiting for temporary adapter power-on (up to 20s)')
    def poll():
        try:return attempt()
        except Exception as e:
            if not transient(e):raise
            base.log('Adapter power-on pending: '+str(e))
            return False
    wait_for(poll,20,canceled)
    base.log('Temporary adapter Powered=true verified')

def wait_for(predicate, seconds, canceled=lambda:False):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        if canceled():raise InterruptedError('Exit requested')
        try:result=predicate()
        except Exception as e:
            if not transient(e):raise
            base.log('Bluetooth state not ready: '+str(e));result=False
        if result:return result
        time.sleep(.1)
    raise TimeoutError('Timed out waiting for Bluetooth process/state')

def stop_owned(proc,seconds=5):
    if proc.poll() is not None:return
    proc.terminate()
    try:proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        proc.kill();proc.wait(timeout=2)

def restore_props(bluez,path,original):
    current=bluez.snapshot().get(path,{}).get(ADAPTER)
    if current is None or str(current.get('Address'))!=str(original.get('Address')):
        raise RuntimeError('Adapter identity changed; refusing settings restore')
    for key in FIELDS:
        if key in original and current.get(key)!=original[key]:
            retry_transient(lambda:bluez.set(path,key,original[key]),'Restore '+key,seconds=8)
            base.log('Supervisor restored adapter '+key)
    # Verify all restored values.
    new=bluez.snapshot().get(path,{}).get(ADAPTER,{})
    mismatch=[k for k in FIELDS if k in original and new.get(k)!=original[k]]
    if mismatch:raise RuntimeError('Adapter readback mismatch '+str(mismatch))
    if int(new.get('Class',0)) != int(original.get('Class',0)):
        worker.class_write(int(path.rsplit('hci',1)[1]),int(original['Class']))
        base.log('Requested original Class of Device restore after daemon restart')
    base.log('Original adapter properties verified')

def main(argv=None):
    argv=list(sys.argv[1:] if argv is None else argv)
    # Worker args are forwarded unchanged; supervisor knows the overall deadline.
    ap=argparse.ArgumentParser(add_help=False)
    ap.add_argument('--timeout',type=int,default=0,help='optional session timeout in seconds (0 = unlimited)')
    ap.add_argument('--no-restart',action='store_true')
    ap.add_argument('--legacy-plugins',action='store_true',help='use v0.5.2 temporary daemon plugin selection')
    ap.add_argument('--stop',action='store_true',help='request graceful exit of current supervisor')
    display_group=ap.add_mutually_exclusive_group()
    display_group.add_argument('--keep-screen-on',action='store_true')
    display_group.add_argument('--screen-off',action='store_true',help='blank supported backlight (default)')
    ap.add_argument('--screen-probe',action='store_true',help='read-only display diagnostics; no Bluetooth changes')
    ap.add_argument('--screen-on',action='store_true',help='restore saved backlight via SSH')
    parsed,forward=ap.parse_known_args(argv)
    base.configure_logging(any(flag in forward for flag in ('--verbose','--debug','--hci')))
    if parsed.timeout<0:ap.error('--timeout cannot be negative')
    display=Backlight(base.LOCK.parent/'knulli2switch-screen.json',base.log,error=base.error)
    if parsed.screen_probe:
        for line in probe_backlight():print(line)
        return 0
    if parsed.screen_on:
        ok=display.restore();print('Backlight restored (if saved).' if ok else 'Backlight restore failed; check log.')
        return 0 if ok else 1
    temporary_command=LEGACY_TEMP if parsed.legacy_plugins else TEMP
    stopfile=base.LOCK.parent/'switch2bridge.stop'
    if parsed.stop:
        stopfile.parent.mkdir(parents=True,exist_ok=True)
        stopfile.touch()
        print('Knulli2Switch exit requested (if running).')
        return 0
    if '--help' in argv or '-h' in argv:
        print('Knulli2Switch v0.6.4: unlimited by default; --timeout SECONDS sets a limit.\nScreen blanks by default on supported drivers; --keep-screen-on skips blanking. --screen-probe inspects display. --screen-on restores a saved backlight; --stop requests exit.\nErrors only by default; --verbose enables session diagnostics, --debug adds packet/input details, --hci captures Bluetooth traffic.')
        return subprocess.call([sys.executable,str(Path(__file__).with_name('switch2bridge.py')),'--help'])
    base.LOG.parent.mkdir(parents=True,exist_ok=True);base.LOCK.parent.mkdir(parents=True,exist_ok=True)
    lock=base.LOCK.open('a+')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:lock.close();base.error('Another Knulli2Switch instance is running');return 2
    stopfile.unlink(missing_ok=True)
    base.begin_report('Knulli2Switch v0.6.4 supervised Classic HID\n')
    base.log('=== Knulli2Switch v0.6.4 supervisor started ===')
    bluez=None;dev=None;temp=None;child=None;original=None;path=None
    stopped_original=False;original_pid=None;identity=None;status=0
    signal_exit=[False]
    signal.signal(signal.SIGTERM,lambda *_:signal_exit.__setitem__(0,True))
    signal.signal(signal.SIGINT,lambda *_:signal_exit.__setitem__(0,True))
    deadline=time.monotonic()+max(30,parsed.timeout) if parsed.timeout else None
    base.log('Session timeout: '+('unlimited' if deadline is None else str(max(30,parsed.timeout))+' seconds'))
    monitor=None;exit_reason=None;stage='initialization'
    def restore_screen():
        # A backlight problem must never prevent stopping the worker/restoring BlueZ.
        try:return display.restore() if display.journal.exists() else True
        except Exception as e:base.error('Screen restoration exception: '+str(e));return False
    def canceled():
        nonlocal exit_reason
        if exit_reason:return True
        if signal_exit[0]:exit_reason='SIGINT/SIGTERM'
        elif stopfile.exists():exit_reason='SSH stop request'
        elif deadline is not None and time.monotonic()>=deadline:exit_reason='safety timeout'
        elif monitor and monitor.poll():exit_reason='physical exit shortcut or input device lost'
        if exit_reason:base.log('Supervisor exit requested: '+exit_reason)
        return bool(exit_reason)
    try:
        import dbus
        from evdev import InputDevice
        dev=InputDevice('/dev/input/event1');os.set_blocking(dev.fd,False);monitor=ExitMonitor(dev)
        base.log('Supervisor exit monitor active: /dev/input/event1 name='+str(getattr(dev,'name','unknown'))+'; Fn+Start (1.5s)')
        # Recover an interrupted previous blanking before starting any BT work.
        if not restore_screen():base.error('Previous backlight restore pending; not blanking again')
        stage='BlueZ preflight'
        bluez=Bluez(dbus)
        original_pid=bluez.owner()
        if original_pid is None:raise RuntimeError('BlueZ daemon is not running; enable Bluetooth in KNULLI')
        identity=proc_identity(original_pid)
        path,original=select_idle(bluez.snapshot())
        free,psm=probe_ports(str(original['Address']))
        if not free:
            base.log('Classic HID port 0x%04x is occupied'%psm)
            if parsed.no_restart:raise RuntimeError('--no-restart requested; no daemon changes made')
            if not exact_original(identity):
                raise RuntimeError('Daemon invocation differs from confirmed KNULLI command; refusing restart: '+str(identity))
            if canceled():raise InterruptedError('Exit requested before daemon swap')
            # Recheck just before stopping the daemon. Never kill a replacement PID.
            select_idle(bluez.snapshot())
            if bluez.owner()!=original_pid or proc_identity(original_pid)!=identity:
                raise RuntimeError('BlueZ owner changed; refusing restart')
            base.log('Stopping verified KNULLI bluetoothd PID %d (SIGTERM)'%original_pid)
            stage='stop original daemon'
            stopped_original=True
            os.kill(original_pid,signal.SIGTERM)
            wait_for(lambda:bluez.owner() is None and proc_identity(original_pid)!=identity,8,canceled)
            if canceled():raise InterruptedError('Exit requested')
            # NUXBT-like minimal daemon; original invocation restored on exit.
            stage='start temporary daemon'
            with (DAEMONLOG if base.DIAGNOSTICS else Path(os.devnull)).open('a') as out:
                temp=subprocess.Popen(temporary_command,stdin=subprocess.DEVNULL,stdout=out,stderr=out,start_new_session=True)
            base.log('Started temporary bluetoothd PID %d: %s'%(temp.pid,' '.join(temporary_command)))
            def temporary_ready():
                if temp.poll() is not None:raise RuntimeError('Temporary daemon exited: '+str(temp.returncode))
                owner=bluez.owner()
                if owner is not None and owner!=temp.pid:raise RuntimeError('Another service took BlueZ ownership; refusing to interfere')
                if owner==temp.pid:
                    m=bluez.snapshot()
                    return m.get(path,{}).get(ADAPTER)
            stage='wait for temporary D-Bus adapter'
            props=wait_for(temporary_ready,15,canceled)
            base.log('Temporary daemon adapter object ready; Powered='+str(props.get('Powered')))
            if str(props['Address'])!=str(original['Address']):raise RuntimeError('Adapter address changed')
            stage='power on temporary adapter'
            ensure_powered(bluez,path,original['Address'],dbus,canceled)
            # A brief settle period after power readback, with hotkeys polled.
            settle_adapter(canceled)
            stage='probe Classic HID ports'
            free,psm=probe_ports(str(original['Address']))
            if not free:raise RuntimeError('HID port still occupied with temporary daemon: 0x%04x'%psm)
            base.log('PASS: both Classic HID ports free after temporary daemon start')
        if canceled():raise InterruptedError('Exit requested')
        stage='launch Classic worker'
        remaining=max(30,int(deadline-time.monotonic())) if deadline is not None else 0
        env=dict(os.environ,S2B_LOCK_FD=str(lock.fileno()))
        child=subprocess.Popen([sys.executable,str(Path(__file__).with_name('switch2bridge.py')),
                '--timeout',str(remaining),*forward],env=env,pass_fds=(lock.fileno(),))
        base.log('Classic worker started PID %d'%child.pid)
        stage='supervise Classic worker'
        if not parsed.keep_screen_on and child.poll() is None and not canceled():
            try:display.blank()
            except Exception as e:base.error('Screen blanking exception; controller stays active: '+str(e))
        else:base.log('Screen unchanged (blanking skipped)')
        while child.poll() is None:
            if canceled():
                base.log('Supervisor stopping Classic worker')
                stop_owned(child,12)
                break
            time.sleep(.05)
        status=child.returncode or 0
        if status:base.error('Classic worker exited with status=%d'%status)
        else:base.log('Classic worker exited with status=0')
    except InterruptedError as e:base.log(str(e))
    except Exception as e:
        status=1;base.error('Supervisor error during '+stage+': '+str(e));base.error(traceback.format_exc());base.report('SUPERVISOR ERROR',stage+': '+str(e))
    finally:
        if child is not None:
            try:stop_owned(child,12)
            except Exception as e:base.error('Worker shutdown warning: '+str(e));status=1
        if temp is not None:
            try:stop_owned(temp,5)
            except Exception as e:base.error('Temporary daemon shutdown warning: '+str(e));status=1
        if stopped_original and bluez is not None:
            try:
                # A service manager may have restored the daemon already. Never kill a foreign owner.
                owner=bluez.owner()
                # If an exit arrived while SIGTERM was still draining, let that
                # exact old process finish before deciding whether to relaunch.
                if owner==original_pid and proc_identity(owner)==identity:
                    try:
                        wait_for(lambda:bluez.owner()!=original_pid or proc_identity(original_pid)!=identity,5)
                    except TimeoutError:base.error('Original daemon still present after SIGTERM; not forcing it')
                    owner=bluez.owner()
                if owner is None:
                    # Wait briefly for the original process to terminate / for an automatic restart.
                    for _ in range(10):
                        time.sleep(.1);owner=bluez.owner()
                        if owner is not None:break
                if owner is None:
                    with (DAEMONLOG if base.DIAGNOSTICS else Path(os.devnull)).open('a') as out:
                        restored=subprocess.Popen(ORIGINAL,stdin=subprocess.DEVNULL,stdout=out,stderr=out,start_new_session=True)
                    base.log('Restarted original KNULLI bluetoothd command')
                def original_ready():
                    pid=bluez.owner()
                    if pid is None:return False
                    if not exact_original(proc_identity(pid)):raise RuntimeError('Unexpected BlueZ owner; not touched')
                    m=bluez.snapshot()
                    return pid if ADAPTER in m.get(path,{}) else False
                pid=wait_for(original_ready,12)
                base.log('Original KNULLI bluetoothd verified PID %d'%pid)
                restore_props(bluez,path,original)
                base.report('SUPERVISOR RESTORE','Original daemon command and adapter settings verified.')
            except Exception as e:
                status=1;base.error('RESTORE WARNING: '+str(e)+'; reboot handheld to recover normal Bluetooth')
                base.report('SUPERVISOR RESTORE WARNING',str(e)+'; reboot handheld.')
        # Restore the display after the critical Bluetooth cleanup, regardless of earlier errors.
        if not restore_screen():status=1
        if bluez:
            try:bluez.close()
            except Exception:pass
        if dev:
            try:dev.close()
            except Exception:pass
        stopfile.unlink(missing_ok=True)
        lock.close();base.log('=== Knulli2Switch v0.6.4 supervisor stopped (exit=%d) ==='%status)
    return status
if __name__=='__main__':sys.exit(main())
