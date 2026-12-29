"""Reversible Linux backlight control; never suspend or power down the handheld."""
import json, os, fcntl, tempfile, shutil, array
from pathlib import Path
from contextlib import contextmanager

class SunxiDisplay:
    """H700 brightness-only interface verified on the user's actual handheld."""
    GET_BRIGHTNESS=0x103
    SET_BRIGHTNESS=0x102
    def __init__(self,node=Path('/dev/disp'),selector=Path('/sys/class/disp/disp/attr/disp')):
        self.node=Path(node);self.selector=Path(selector)

    def available(self):
        try:return self.node.is_char_device() and self.selector.read_text().strip()=='0'
        except OSError:return False

    def _ioctl(self,command,value=0):
        if not self.available():raise OSError('Allwinner display channel 0 unavailable')
        fd=os.open(str(self.node),os.O_RDWR)
        try:
            # Four native-width unsigned longs, same ABI as the successful SSH test.
            args=array.array('L',[0,value,0,0])
            return fcntl.ioctl(fd,command,args,True)
        finally:os.close(fd)

    def get(self):
        value=self._ioctl(self.GET_BRIGHTNESS)
        if not 0<=value<=255:raise ValueError('Unexpected Allwinner brightness: '+str(value))
        return value

    def set(self,value):
        if type(value) is not int or not 0<=value<=255:
            raise ValueError('Invalid Allwinner brightness value')
        result=self._ioctl(self.SET_BRIGHTNESS,value)
        if result!=0:raise OSError('Allwinner brightness ioctl returned '+str(result))
        if self.get()!=value:raise OSError('Allwinner brightness readback mismatch')

class Backlight:
    def __init__(self,journal,log,root=Path('/sys/class/backlight'),sunxi=None,error=None):
        self.journal=Path(journal);self.root=Path(root);self.log=log;self.error=error if error is not None else log
        self.sunxi=sunxi if sunxi is not None else SunxiDisplay()

    @contextmanager
    def guard(self):
        self.journal.parent.mkdir(parents=True,exist_ok=True)
        with self.journal.with_suffix('.lock').open('a+') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            yield

    def _value(self,path):
        return int(path.read_text().strip())

    def _write(self,path,value):
        if self._value(path)==value:return
        path.write_text(str(value)+'\n')
        if self._value(path)!=value:
            raise OSError('Backlight readback mismatch: '+str(path))

    def _save(self,state):
        fd,name=tempfile.mkstemp(prefix='.k2s-screen-',dir=self.journal.parent)
        try:
            with os.fdopen(fd,'w') as f:
                json.dump(state,f);f.flush();os.fsync(f.fileno())
            os.replace(name,self.journal)
        finally:
            Path(name).unlink(missing_ok=True)

    def _restore(self):
        if not self.journal.exists():return True
        try:
            state=json.loads(self.journal.read_text())
            if state.get('backend')=='sunxi':
                if state.get('channel')!=0 or type(state.get('brightness')) is not int or not 1<=state['brightness']<=255:
                    raise ValueError('Invalid saved Allwinner brightness')
                self.sunxi.set(state['brightness'])
                self.journal.unlink()
                self.log('Allwinner backlight restored: brightness=%d'%state['brightness'])
                return True
            if state.get('backend','sysfs')!='sysfs':raise ValueError('Unknown backlight backend')
            name=state['device']
            if not isinstance(name,str) or not name or Path(name).name!=name or name in ('.','..'):
                raise ValueError('Invalid backlight journal device')
            dev=self.root/name
            maximum=self._value(dev/'max_brightness')
            brightness=state['brightness'];power=state['power']
            if maximum!=state['maximum'] or not isinstance(brightness,int) or not 0<=brightness<=maximum:
                raise ValueError('Backlight journal does not match device')
            if power not in (None,0,1,2,3,4):raise ValueError('Invalid saved power')
            # Restore brightness before unblanking. Try both even if one fails.
            errors=[]
            for path,val in ((dev/'brightness',brightness),(dev/'bl_power',power)):
                if val is None:continue
                try:self._write(path,val)
                except (OSError,ValueError) as e:errors.append(str(e))
            if errors:raise OSError('; '.join(errors))
            self.journal.unlink()
            self.log('Backlight restored: %s brightness=%d power=%s'%(name,brightness,power))
            return True
        except (OSError,ValueError,KeyError,TypeError) as e:
            self.error('SCREEN RESTORE WARNING: '+str(e)+'; use --screen-on or reboot')
            return False

    def restore(self):
        try:
            with self.guard():return self._restore()
        except OSError as e:
            self.error('SCREEN RESTORE WARNING: '+str(e));return False

    def blank(self):
        try:
            with self.guard():
                # Recover any previous interrupted session before taking a new snapshot.
                if not self._restore():return False
                devices=[d for d in self.root.iterdir() if (d/'brightness').exists() and (d/'max_brightness').exists()] if self.root.is_dir() else []
                if not devices and self.sunxi.available():
                    previous=self.sunxi.get()
                    # Never create a recovery journal whose saved brightness is already zero.
                    if not 1<=previous<=255:
                        self.error('Allwinner backlight left unchanged: unexpected initial brightness '+str(previous))
                        return False
                    self._save({'backend':'sunxi','channel':0,'brightness':previous})
                    try:
                        self.sunxi.set(0)
                        self.log('Allwinner backlight blanked: saved brightness=%d; Bluetooth and local exits remain active'%previous)
                        return True
                    except (OSError,ValueError):
                        self._restore();raise
                if len(devices)!=1:
                    self.error('Screen left unchanged: expected one writable backlight, found %d'%len(devices));return False
                dev=devices[0];maximum=self._value(dev/'max_brightness');brightness=self._value(dev/'brightness')
                if maximum<=0 or not 0<=brightness<=maximum:raise ValueError('Invalid backlight range')
                power=None
                if (dev/'bl_power').exists():
                    try:
                        val=self._value(dev/'bl_power')
                        if val in (0,1,2,3,4):power=val
                    except (OSError,ValueError):pass
                self._save({'backend':'sysfs','device':dev.name,'maximum':maximum,'brightness':brightness,'power':power})
                try:
                    self._write(dev/'brightness',0)
                    if power is not None:
                        try:self._write(dev/'bl_power',4)
                        except (OSError,ValueError) as e:
                            self.error('Backlight power control unavailable; brightness zero only: '+str(e))
                    self.log('Screen blanked: '+dev.name+'; Bluetooth and local exits remain active')
                    return True
                except (OSError,ValueError):
                    self._restore();raise
        except (OSError,ValueError) as e:
            self.error('Screen left unchanged or restored: '+str(e));return False


def probe_backlight(sysroot=Path('/sys'),devroot=Path('/dev')):
    """Read-only inventory of known display interfaces; never writes."""
    sysroot=Path(sysroot);devroot=Path(devroot)
    lines=[]
    root=sysroot/'class/backlight';disp=sysroot/'class/disp/disp/attr'
    for folder in (root,disp):
        try: lines.append(str(folder)+': '+', '.join(sorted(p.name for p in folder.iterdir())))
        except OSError as e:lines.append(str(folder)+': '+str(e))
    for f in (disp/'lcdbl',disp/'disp',disp/'lcd_status'):
        if f.is_file():
            try:lines.append(str(f)+': '+f.read_text().strip()[:256])
            except OSError as e:lines.append(str(f)+': '+str(e))
    for p in (devroot/'disp',devroot/'fb0'):
        lines.append(str(p)+': '+('present' if p.exists() else 'absent'))
    for name in ('batocera-brightness','brightnessctl','xrandr'):
        lines.append(name+': '+str(shutil.which(name) or 'not found'))
    return lines
