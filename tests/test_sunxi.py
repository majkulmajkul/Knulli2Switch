import sys,tempfile,unittest,json
from pathlib import Path
from unittest.mock import patch,Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
from screen import Backlight,SunxiDisplay

class FakeSunxi:
    def __init__(self,value=123):
        self.value=value;self.sets=[];self.fail=False
    def available(self):return True
    def get(self):return self.value
    def set(self,value):
        self.sets.append(value)
        if self.fail:raise OSError('ioctl failed')
        self.value=value

class SunxiTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.journal=self.root/'state.json'
        self.device=FakeSunxi();self.log=Mock()
        self.screen=Backlight(self.journal,self.log,self.root/'no-backlight',self.device)
    def test_blank_restore(self):
        self.assertTrue(self.screen.blank());self.assertEqual(self.device.value,0)
        self.assertEqual(json.loads(self.journal.read_text()),{'backend':'sunxi','channel':0,'brightness':123})
        self.assertTrue(self.screen.restore());self.assertEqual(self.device.value,123)
        self.assertFalse(self.journal.exists())
    def test_restore_after_interrupted_session(self):
        self.screen.blank()
        other=Backlight(self.journal,self.log,self.root/'no-backlight',self.device)
        self.assertTrue(other.restore());self.assertEqual(self.device.value,123)
    def test_zero_original_invalid(self):
        self.device.value=0
        self.assertFalse(self.screen.blank());self.assertEqual(self.device.sets,[]);self.assertFalse(self.journal.exists())
    def test_bad_original_invalid(self):
        self.device.value=256
        self.assertFalse(self.screen.blank());self.assertEqual(self.device.sets,[])
    def test_restore_failure_preserves_journal(self):
        self.screen.blank();self.device.fail=True
        self.assertFalse(self.screen.restore());self.assertTrue(self.journal.exists())
        self.device.fail=False;self.assertTrue(self.screen.restore())
    def test_blank_failure_rolls_back(self):
        old=self.device.set
        def fail(value):
            if value==0:raise OSError('denied')
            old(value)
        with patch.object(self.device,'set',side_effect=fail):
            self.assertFalse(self.screen.blank())
        self.assertEqual(self.device.value,123);self.assertFalse(self.journal.exists())
    def test_incorrect_journal_not_written(self):
        self.journal.write_text(json.dumps({'backend':'sunxi','channel':1,'brightness':123}))
        self.assertFalse(self.screen.restore());self.assertEqual(self.device.sets,[])
    def test_native_ioctl_arguments(self):
        driver=SunxiDisplay()
        with patch.object(driver,'available',return_value=True),patch('screen.os.open',return_value=42),patch('screen.os.close') as close,patch('screen.fcntl.ioctl',return_value=123) as ioctl:
            self.assertEqual(driver.get(),123)
            fd,cmd,args,mutate=ioctl.call_args.args
            self.assertEqual((fd,cmd,mutate),(42,0x103,True));self.assertEqual(args.typecode,'L');self.assertEqual(list(args),[0,0,0,0])
            close.assert_called_once_with(42)
    def test_ioctl_set_reads_back(self):
        driver=SunxiDisplay()
        with patch.object(driver,'_ioctl',side_effect=[0,0]) as call:
            driver.set(0)
            self.assertEqual([x.args for x in call.call_args_list],[(0x102,0),(0x103,)])
    def test_ioctl_mismatched_readback(self):
        driver=SunxiDisplay()
        with patch.object(driver,'_ioctl',side_effect=[0,128]):
            with self.assertRaises(OSError):driver.set(0)
    def test_no_device_no_ioctl(self):
        driver=SunxiDisplay(self.root/'none',self.root/'none')
        with patch('screen.os.open') as op:
            with self.assertRaises(OSError):driver.get()
            op.assert_not_called()
