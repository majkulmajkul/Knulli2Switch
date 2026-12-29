import sys,tempfile,unittest,fcntl
from pathlib import Path
base=Path(__file__).resolve().parents[1];sys.path.insert(0,str(base))
import install
class InstallTests(unittest.TestCase):
    def test_migration(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);old=root/'system/switch2bridge';old.mkdir(parents=True)
            (old/'input-map.json').write_text('custom')
            ports=root/'roms/ports';ports.mkdir(parents=True)
            launcher=ports/'Switch2Bridge.sh';launcher.write_text('#!/bin/sh\nexec python3 /userdata/system/switch2bridge/bin/supervisor.py "$@"\n')
            install.install(base,root)
            self.assertFalse(launcher.exists());self.assertTrue((old/'Switch2Bridge.sh.disabled').exists())
            app=root/'system/knulli2switch'
            self.assertEqual((app/'input-map.json').read_text(),'custom')
            self.assertTrue((ports/'Knulli2Switch.sh').exists())
            (app/'input-map.json').write_text('new')
            install.install(base,root)
            self.assertEqual((app/'input-map.json').read_text(),'new')
    def test_active_lock(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);run=root/'system/run';run.mkdir(parents=True)
            with (run/'switch2bridge.lock').open('a+') as fd:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with self.assertRaises(RuntimeError):install.install(base,root)

    def test_upgrade_v060_launcher(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);ports=root/'roms/ports';ports.mkdir(parents=True)
            p=ports/'Knulli2Switch.sh';p.write_text(install.LAUNCHER_060)
            install.install(base,root)
            self.assertEqual(p.read_text(),install.LAUNCHER)
            self.assertIn('knulli2switch-launcher.log',p.read_text())

    def test_upgrade_v063_launcher(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);ports=root/'roms/ports';ports.mkdir(parents=True)
            p=ports/'Knulli2Switch.sh';p.write_text(install.LAUNCHER_063)
            install.install(base,root)
            self.assertEqual(p.read_text(),install.LAUNCHER)
            self.assertNotIn('launcher invoked',p.read_text())
