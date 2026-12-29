import sys,tempfile,unittest,json
from pathlib import Path
from unittest.mock import patch,Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
from screen import Backlight,probe_backlight
class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'backlight';self.root.mkdir()
        self.dev=self.root/'panel';self.dev.mkdir()
        for k,v in [('brightness',67),('max_brightness',100),('bl_power',0)]:
            (self.dev/k).write_text(str(v))
        self.journal=Path(self.temp.name)/'state.json'
        self.log=Mock();self.screen=Backlight(self.journal,self.log,self.root)
    def val(self,name):return int((self.dev/name).read_text())
    def test_blank_restore(self):
        self.assertTrue(self.screen.blank());self.assertEqual(self.val('brightness'),0);self.assertEqual(self.val('bl_power'),4)
        self.assertTrue(self.journal.exists());self.assertTrue(self.screen.restore())
        self.assertEqual(self.val('brightness'),67);self.assertEqual(self.val('bl_power'),0);self.assertFalse(self.journal.exists())
    def test_recover_new_instance(self):
        self.screen.blank()
        self.assertTrue(Backlight(self.journal,self.log,self.root).restore())
        self.assertEqual(self.val('brightness'),67)
    def test_no_bl_power(self):
        (self.dev/'bl_power').unlink()
        self.assertTrue(self.screen.blank());self.assertTrue(self.screen.restore());self.assertEqual(self.val('brightness'),67)
    def test_multiple_devices_no_blank(self):
        other=self.root/'other';other.mkdir()
        for k in ('brightness','max_brightness'):(other/k).write_text('100')
        self.assertFalse(self.screen.blank());self.assertEqual(self.val('brightness'),67)
    def test_blank_failure_rolls_back(self):
        old=self.screen._write
        def fail(path,value):
            if path.name=='brightness' and value==0:raise OSError('denied')
            old(path,value)
        with patch.object(self.screen,'_write',side_effect=fail):self.assertFalse(self.screen.blank())
        self.assertEqual(self.val('brightness'),67);self.assertFalse(self.journal.exists())
    def test_failed_restore_preserves_journal(self):
        self.screen.blank()
        with patch.object(self.screen,'_write',side_effect=OSError('denied')):self.assertFalse(self.screen.restore())
        self.assertTrue(self.journal.exists());self.assertTrue(self.screen.restore())
    def test_invalid_journal(self):
        self.journal.write_text(json.dumps({'device':'../panel','maximum':100,'brightness':67,'power':0}))
        self.assertFalse(self.screen.restore());self.assertEqual(self.val('brightness'),67)
    def test_no_device(self):
        self.dev.rename(Path(self.temp.name)/'removed')
        self.assertFalse(self.screen.blank());self.assertFalse(self.journal.exists())

    def test_probe_never_changes_brightness(self):
        sysroot=Path(self.temp.name)/'sys';disp=sysroot/'class/disp/disp/attr';disp.mkdir(parents=True)
        (disp/'lcdbl').write_text('123')
        result=probe_backlight(sysroot,Path(self.temp.name)/'dev')
        self.assertTrue(any('lcdbl: 123' in x for x in result))
        self.assertEqual((disp/'lcdbl').read_text(),'123')
    def test_busy_screen_lock_returns(self):
        with self.screen.guard():
            self.assertFalse(self.screen.restore())
