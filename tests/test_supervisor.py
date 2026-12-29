import os, sys, tempfile, types, unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import supervisor as s

class SupervisorTests(unittest.TestCase):
    def test_exact_daemon_flags(self):
        self.assertEqual(s.TEMP,(s.EXE,'--compat','--noplugin=*','--nodetach'))
        self.assertEqual(s.LEGACY_TEMP,(s.EXE,'--noplugin=sixaxispair,input','--nodetach'))
        self.assertTrue(s.exact_original((s.EXE,s.ORIGINAL,'123')))
        self.assertFalse(s.exact_original((s.EXE,s.TEMP,'123')))
    def test_idle_rules(self):
        p='/org/bluez/hci0'
        m={p:{s.ADAPTER:{'Powered':True,'Address':'68:8F:C9:0D:B8:76'}}}
        self.assertEqual(s.select_idle(m)[0],p)
        m[p+'/dev_X']={'org.bluez.Device1':{'Connected':True}}
        with self.assertRaises(RuntimeError):s.select_idle(m)
    def test_busy_port_released(self):
        class Sock:
            closed=False
            def close(self):self.closed=True
        first=Sock()
        with patch.object(s.worker,'listener',side_effect=[first,OSError(98,'busy')]):
            self.assertEqual(s.probe_ports('X'),(False,19))
        self.assertTrue(first.closed)
    def scenario(self,which,diagnostics=None):
        from contextlib import ExitStack
        path='/org/bluez/hci0'; current={'pid':11}; events=[]
        clock=[0.];worker_args=[]
        command=s.LEGACY_TEMP if which=='legacy' else s.TEMP
        class Dev:
            fd=100
            def read_one(self):return None
            def close(self):pass
        class B:
            def __init__(self,_):self.props={'Powered':True,'Address':'68:8F:C9:0D:B8:76','Class':0x6c0000,'Alias':'Pro Controller','PairableTimeout':0,'DiscoverableTimeout':180,'Pairable':True,'Discoverable':False}
            def owner(self):return current['pid']
            def snapshot(self):return {path:{s.ADAPTER:dict(self.props)}}
            def set(self,p,k,v):self.props[k]=v;events.append(('set',k,v))
            def close(self):pass
        def ident(pid):
            if current['pid']!=pid:return None
            return (s.EXE,command if pid==12 else s.ORIGINAL,str(pid))
        def kill(pid,sig):
            self.assertEqual(pid,11)
            events.append('stop-original');current['pid']=None
        class Proc:
            def __init__(self,args):
                self.args=args;self.pid=12 if tuple(args)==command else 13
                self.returncode=None
                if tuple(args)==command:current['pid']=12;events.append('temp')
                elif tuple(args)==s.ORIGINAL:current['pid']=13;events.append('restore')
                else:
                    self.assert_worker_args(args);worker_args.extend(args)
                    self.returncode=None if which in ('long','keep-screen','screen-worker-fails') else 1 if which=='worker-fails' else 0
                    self.poll_count=0;events.append('worker')
            def assert_worker_args(self,args):
                seconds=int(args[args.index('--timeout')+1])
                if which=='finite':assert 30<=seconds<=120
                else:assert seconds==0
            
            def poll(self):
                if which in ('long','keep-screen','screen-worker-fails') and self.pid==13 and 'worker' in events and 'restore' not in events:
                    self.poll_count+=1
                    if self.poll_count>=4:self.returncode=1 if which=='screen-worker-fails' else 0
                return self.returncode
            def terminate(self):
                self.returncode=0
                if self.pid==12:current['pid']=None;events.append('stop-temp')
                elif 'restore' not in events:events.append('worker-terminated')
            def wait(self,timeout=None):return self.returncode
            def kill(self):self.terminate()
        def fake_wait(predicate,seconds,canceled=lambda:False):
            if canceled():raise InterruptedError()
            value=predicate()
            if not value:raise TimeoutError()
            return value
        with tempfile.TemporaryDirectory() as td, ExitStack() as st:
            pp=Path(td)
            real_display=s.Backlight
            class FakePanel:
                value=123
                changes=[]
                def available(self):return True
                def get(self):return self.value
                def set(self,v):self.changes.append(v);self.value=v
            panel=FakePanel()
            st.enter_context(patch.object(s,'Backlight',lambda journal,log,**kw:real_display(journal,log,root=pp/'missing',sunxi=panel,**kw)))
            mods={'dbus':types.SimpleNamespace(Boolean=bool),'evdev':types.SimpleNamespace(InputDevice=lambda _:Dev())}
            st.enter_context(patch.dict(sys.modules,mods))
            for obj,name,val in [(s.base,'LOG',pp/'log'),(s.base,'REP',pp/'report'),(s.base,'LOCK',pp/'lock'),(s,'DAEMONLOG',pp/'daemon'),(s,'Bluez',B),(s,'proc_identity',ident),(s.os,'kill',kill),(s.os,'set_blocking',lambda *a:None),(s.signal,'signal',lambda *a:None),(s.subprocess,'Popen',lambda args,**kw:Proc(args)),(s,'wait_for',fake_wait),(s,'settle_adapter',lambda _:None),(s.time,'sleep',lambda n:clock.__setitem__(0,clock[0]+(601 if which=='long' and n==.05 else n))),(s.time,'monotonic',lambda:clock[0])]:
                st.enter_context(patch.object(obj,name,val))
            st.enter_context(patch.object(s,'probe_ports',side_effect=[(False,17),(False,17) if which=='still-busy' else (True,None)]))
            # Old diagnostic files must not be changed by normal runs.
            (pp/'report').write_text('previous report')
            (pp/'daemon').write_text('previous daemon output')
            (pp/'log').write_text('previous log\n')
            args=['--no-restart'] if which=='no-restart' else ['--legacy-plugins'] if which=='legacy' else ['--timeout','120'] if which=='finite' else ['--keep-screen-on'] if which=='keep-screen' else []
            if diagnostics:args.append(diagnostics)
            ret=s.main(args)
            log=(pp/'log').read_text()
            if diagnostics:
                self.assertIn('Original KNULLI bluetoothd verified',log)
                self.assertIn('v0.6.4', (pp/'report').read_text())
                self.assertIn(diagnostics,worker_args)
            else:
                self.assertEqual((pp/'report').read_text(),'previous report')
                self.assertEqual((pp/'daemon').read_text(),'previous daemon output')
                if ret==0:self.assertEqual(log,'previous log\n')
                else:
                    self.assertIn('ERROR:',log)
                    self.assertNotIn('Original KNULLI bluetoothd verified',log)
            if which=='no-restart':
                self.assertEqual(events,[]);self.assertEqual(ret,1);self.assertEqual(current['pid'],11)
            else:
                expected=['stop-original','temp']+([] if which=='still-busy' else ['worker'])+['stop-temp','restore']
                self.assertEqual(events,expected)
                self.assertEqual(current['pid'],13)
                self.assertEqual(ret,0 if which in ('success','legacy','long','finite','keep-screen') else 1)
                self.assertEqual(panel.value,123)
                self.assertEqual(panel.changes,[0,123] if which in ('long','screen-worker-fails') else [])
                self.assertFalse((pp/'knulli2switch-screen.json').exists())
    def test_unlimited_beyond_600_seconds(self):self.scenario('long')
    def test_keep_screen_on(self):self.scenario('keep-screen')
    def test_screen_restored_on_worker_failure(self):self.scenario('screen-worker-fails')
    def test_optional_timeout_forwarded(self):self.scenario('finite')
    def test_legacy_swap_restore(self):self.scenario('legacy')
    def test_swap_restore(self):self.scenario('success')
    def test_verbose_session(self):self.scenario('success','--verbose')
    def test_debug_session(self):self.scenario('success','--debug')
    def test_hci_session(self):self.scenario('success','--hci')
    def test_worker_failure_restores(self):self.scenario('worker-fails')
    def test_busy_after_swap_restores(self):self.scenario('still-busy')
    def test_no_restart_leaves_daemon(self):self.scenario('no-restart')

if __name__=='__main__':unittest.main()
