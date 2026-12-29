import sys,tempfile,types,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import supervisor as s

class Busy(Exception):
    def get_dbus_name(self):return 'org.bluez.Error.Busy'

class RetryTests(unittest.TestCase):
    def test_adapter_busy_then_powered(self):
        path='/org/bluez/hci0'
        class Bluez:
            calls=0;powered=False
            def snapshot(self):return {path:{s.ADAPTER:{'Address':'A','Powered':self.powered}}}
            def set(self,p,k,v):
                self.calls+=1
                if self.calls<3:raise Busy('temporarily busy')
                self.powered=True
        b=Bluez();clock=[0.]
        with tempfile.TemporaryDirectory() as td,patch.object(s.base,'DIAGNOSTICS',True),patch.object(s.base,'LOG',Path(td)/'log'),patch.object(s.time,'monotonic',side_effect=lambda:clock[0]),patch.object(s.time,'sleep',side_effect=lambda n:clock.__setitem__(0,clock[0]+n)):
            s.ensure_powered(b,path,'A',types.SimpleNamespace(Boolean=bool))
            self.assertEqual(b.calls,3);self.assertTrue(b.powered)
            self.assertIn('Adapter power-on pending',s.base.LOG.read_text())
    def test_busy_cancel(self):
        path='/org/bluez/hci0'
        class Bluez:
            def snapshot(self):return {path:{s.ADAPTER:{'Address':'A','Powered':False}}}
            def set(self,*a):raise Busy()
        clock=[0.]
        with tempfile.TemporaryDirectory() as td,patch.object(s.base,'LOG',Path(td)/'log'),patch.object(s.time,'monotonic',side_effect=lambda:clock[0]),patch.object(s.time,'sleep',side_effect=lambda n:clock.__setitem__(0,clock[0]+n)):
            with self.assertRaises(InterruptedError):s.ensure_powered(Bluez(),path,'A',types.SimpleNamespace(Boolean=bool),lambda:clock[0]>=1)
    def test_permanent_error_not_retried(self):
        class Denied(Exception):
            def get_dbus_name(self):return 'org.bluez.Error.NotAuthorized'
        with self.assertRaises(Denied):s.retry_transient(lambda:(_ for _ in ()).throw(Denied()),'denied')
    def test_hotkeys_from_readback(self):
        for keys in ([312,311],[310,311,312]):
            class Dev:
                def read_one(self):return None
                def active_keys(self):return keys
            clock=[0.]
            with tempfile.TemporaryDirectory() as td,patch.object(s.base,'LOG',Path(td)/'log'),patch.object(s.time,'monotonic',side_effect=lambda:clock[0]):
                mon=s.ExitMonitor(Dev());self.assertFalse(mon.poll())
                clock[0]=1.6;self.assertTrue(mon.poll())
    def test_home_chord_never_exits(self):
        class Dev:
            def read_one(self):return None
            def active_keys(self):return [310,311]
        clock=[0.]
        with tempfile.TemporaryDirectory() as td,patch.object(s.base,'LOG',Path(td)/'log'),patch.object(s.time,'monotonic',side_effect=lambda:clock[0]):
            mon=s.ExitMonitor(Dev())
            for t in (0.,1.6,10.,600.,3600.):
                clock[0]=t;self.assertFalse(mon.poll())
    def test_ssh_stop_marker(self):
        with tempfile.TemporaryDirectory() as td,patch.object(s.base,'LOCK',Path(td)/'lock'):
            self.assertEqual(s.main(['--stop']),0)
            self.assertTrue((Path(td)/'switch2bridge.stop').exists())
    def test_busy_timeout(self):
        path='/org/bluez/hci0'
        class Bluez:
            def snapshot(self):return {path:{s.ADAPTER:{'Address':'A','Powered':False}}}
            def set(self,*a):raise Busy()
        clock=[0.]
        with tempfile.TemporaryDirectory() as td,patch.object(s.base,'LOG',Path(td)/'log'),patch.object(s.time,'monotonic',side_effect=lambda:clock[0]),patch.object(s.time,'sleep',side_effect=lambda n:clock.__setitem__(0,clock[0]+n)):
            with self.assertRaises(TimeoutError):s.ensure_powered(Bluez(),path,'A',types.SimpleNamespace(Boolean=bool))
            self.assertGreaterEqual(clock[0],20)

if __name__=='__main__':unittest.main()
