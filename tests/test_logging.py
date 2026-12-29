import os,sys,tempfile,unittest,subprocess
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'bin'))
sys.path.insert(0,str(ROOT))
import ble_probe as base
import switch2bridge as worker
from screen import Backlight
import install

class LoggingTests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root=Path(td.name)
        for key,path in [('LOG','log'),('REP','report'),('LOCK','lock')]:
            p=patch.object(base,key,self.root/path);p.start();self.addCleanup(p.stop)
        self.addCleanup(base.configure_logging,False)
        base.configure_logging(False)
    def test_errors_only(self):
        base.log('start');base.begin_report('header');base.report('test','message')
        self.assertFalse(base.LOG.exists())
        self.assertFalse(base.REP.exists())
        base.error('failure')
        self.assertIn('ERROR: failure',base.LOG.read_text())
        self.assertNotIn('start',base.LOG.read_text())
    def test_diagnostics_opt_in(self):
        base.configure_logging(True)
        base.log('start');base.begin_report('header');base.report('test','message')
        base.error('failure')
        self.assertIn('start',base.LOG.read_text())
        self.assertIn('ERROR: failure',base.LOG.read_text())
        self.assertIn('message',base.REP.read_text())
        base.configure_logging(False)
        base.log('stop');base.report('test','hide')
        self.assertNotIn('stop',base.LOG.read_text())
        self.assertNotIn('hide',base.REP.read_text())
    def test_screen_problem_logged_in_quiet_mode(self):
        journal=self.root/'screen.json';journal.write_text('broken')
        self.assertFalse(Backlight(journal,base.log,error=base.error).restore())
        self.assertIn('ERROR: SCREEN RESTORE WARNING',base.LOG.read_text())
    def test_worker_import_failure_logged(self):
        for flag,verbose in [('',False),('--verbose',True),('--debug',True),('--hci',True)]:
            base.LOG.unlink(missing_ok=True);base.REP.unlink(missing_ok=True)
            with patch.dict(sys.modules,{'dbus':None}),patch.object(sys,'argv',['worker']+([flag] if flag else [])),patch.object(worker.signal,'signal'):
                self.assertEqual(worker.main(),1)
            log=base.LOG.read_text()
            self.assertIn('ERROR: Classic backend error',log)
            self.assertEqual('Classic HID started' in log,verbose)
            self.assertEqual(base.REP.exists(),verbose)
    def test_launcher_only_records_stderr(self):
        # Run the actual shell template with a local stub Python entry point.
        logs=self.root/'logs';entry=self.root/'supervisor.py'
        entry.write_text("import sys\nprint('routine stdout')\nif '--fail' in sys.argv: print('failure stderr',file=sys.stderr)\n")
        launcher=self.root/'Knulli2Switch.sh'
        launcher.write_text(install.LAUNCHER.replace('/userdata/system/logs',str(logs)).replace('/userdata/system/knulli2switch/bin/supervisor.py',str(entry)))
        for args in ([],['--verbose'],['--fail']):
            r=subprocess.run(['sh',str(launcher),*args],capture_output=True,text=True,check=True)
            self.assertIn('routine stdout',r.stdout)
        self.assertEqual((logs/'knulli2switch-launcher.log').read_text(),'failure stderr\n')
