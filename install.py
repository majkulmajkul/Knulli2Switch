"""Install/upgrade under KNULLI /userdata, preserving old configuration."""
import fcntl, shutil, sys, os, time
from pathlib import Path

LAUNCHER_060='''#!/bin/sh
if [ "${1:-}" = "--ble" ]; then
    shift
    exec python3 /userdata/system/knulli2switch/bin/ble_probe.py "$@"
fi
exec python3 /userdata/system/knulli2switch/bin/supervisor.py "$@"
'''
LAUNCHER_063='''#!/bin/sh
LOGDIR=/userdata/system/logs
STARTLOG="$LOGDIR/knulli2switch-launcher.log"
mkdir -p "$LOGDIR" 2>/dev/null || :
if ! ( : >> "$STARTLOG" ) 2>/dev/null; then
    STARTLOG=/tmp/knulli2switch-launcher.log
fi
printf '[%s] Knulli2Switch launcher invoked\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "$STARTLOG"
ENTRY=/userdata/system/knulli2switch/bin/supervisor.py
if [ "${1:-}" = "--ble" ]; then
    shift
    ENTRY=/userdata/system/knulli2switch/bin/ble_probe.py
fi
case "${1:-}" in
    --screen-probe|--screen-on|--stop|--help|-h)
        exec python3 -u "$ENTRY" "$@" 2>> "$STARTLOG"
        ;;
esac
exec python3 -u "$ENTRY" "$@" >> "$STARTLOG" 2>&1
'''
LAUNCHER='''#!/bin/sh
LOGDIR=/userdata/system/logs
STARTLOG="$LOGDIR/knulli2switch-launcher.log"
mkdir -p "$LOGDIR" 2>/dev/null || :
if ! ( : >> "$STARTLOG" ) 2>/dev/null; then
    STARTLOG=/tmp/knulli2switch-launcher.log
fi
ENTRY=/userdata/system/knulli2switch/bin/supervisor.py
if [ "${1:-}" = "--ble" ]; then
    shift
    ENTRY=/userdata/system/knulli2switch/bin/ble_probe.py
fi
exec python3 -u "$ENTRY" "$@" 2>> "$STARTLOG"
'''

def install(base,userdata=Path('/userdata'),uninstall=False):
    base=Path(base);userdata=Path(userdata)
    system=userdata/'system';app=system/'knulli2switch';old=system/'switch2bridge'
    ports=userdata/'roms/ports';run=system/'run'
    for d in (ports,run,system/'logs'):d.mkdir(parents=True,exist_ok=True)
    # Share the previous project's lock to prevent upgrading a running instance.
    with (run/'switch2bridge.lock').open('a+') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError('Stop Knulli2Switch/Switch2Bridge before installation or removal.')
        launcher=ports/'Knulli2Switch.sh'
        if uninstall:
            sys.path.insert(0,str(app/'bin'))
            from screen import Backlight
            if not Backlight(run/'knulli2switch-screen.json',print).restore():
                raise RuntimeError('Restore the screen before uninstalling.')
            if launcher.exists() and launcher.read_text() in (LAUNCHER,LAUNCHER_063,LAUNCHER_060):launcher.unlink()
            if app.exists():shutil.rmtree(app)
            print('Knulli2Switch removed; logs and previous Switch2Bridge backup preserved.')
            return
        if launcher.exists() and launcher.read_text() not in (LAUNCHER,LAUNCHER_063,LAUNCHER_060):
            raise RuntimeError('Existing Knulli2Switch.sh is not the expected launcher; back it up manually first.')
        (app/'bin/nuxproto').mkdir(parents=True,exist_ok=True)
        for name in ('switch2bridge.py','supervisor.py','ble_probe.py','screen.py'):
            shutil.copy2(base/'bin'/name,app/'bin'/name)
        for p in (base/'bin/nuxproto').iterdir():
            if p.suffix in ('.py','.xml'):shutil.copy2(p,app/'bin/nuxproto'/p.name)
        for name in ('README.md','NUXBT-LICENSE.txt','install.py','uninstall.sh'):
            shutil.copy2(base/name,app/name)
        (app/'uninstall.sh').chmod(0o755)
        if (old/'input-map.json').is_file() and not (app/'input-map.json').exists():
            shutil.copy2(old/'input-map.json',app/'input-map.json')
            print('Migrated existing input-map.json.')
        tmp=ports/'.Knulli2Switch.sh.tmp'
        tmp.write_text(LAUNCHER);tmp.chmod(0o755);os.replace(tmp,launcher)
        old_launcher=ports/'Switch2Bridge.sh'
        if old_launcher.is_file():
            if '/userdata/system/switch2bridge/bin/supervisor.py' in old_launcher.read_text():
                old.mkdir(parents=True,exist_ok=True)
                name=old/'Switch2Bridge.sh.disabled'
                if name.exists():name=old/('Switch2Bridge.sh.disabled.'+str(time.time_ns()))
                shutil.move(str(old_launcher),str(name))
                print('Previous launcher backed up to '+str(name))
            else:print('Unrecognized old launcher left untouched.')
        print('Knulli2Switch v0.6.4 installed. Launch Ports -> Knulli2Switch.')
        print('Unlimited session; screen blanking enabled on supported drivers. --keep-screen-on is optional. Hold Fn+Start for two seconds to exit. Press Select+Start for HOME.')
if __name__=='__main__':
    try:install(Path(__file__).resolve().parent,uninstall='--uninstall' in sys.argv[1:])
    except Exception as e:print('Knulli2Switch installation error: '+str(e),file=sys.stderr);sys.exit(1)
