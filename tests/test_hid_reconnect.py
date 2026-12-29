import errno,socket,sys,unittest,struct
from pathlib import Path
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import switch2bridge as s

class HIDReconnectTests(unittest.TestCase):
    def setUp(self):
        self.link=s.HIDSession()
        self.log=Mock();self.report=Mock()
        self.address='68:8F:C9:0D:B8:76'
        self.peer='C8:91:43:01:53:57'
        self.mapping={'keys':s.DEFAULT_KEYS,'axes':s.DEFAULT_AXES}
    def service(self,t=1):
        self.link.service(t,self.address,set(),{},self.mapping,False,self.log,self.report)
    def channels(self,t=1):
        c,i=Mock(),Mock()
        c.recv.side_effect=BlockingIOError()
        i.recv.side_effect=BlockingIOError()
        self.link.add(17,c,self.peer,t); self.link.add(19,i,self.peer,t)
        return c,i
    def test_disconnect_and_reinitialize(self):
        c,i=self.channels()
        self.service()
        old=self.link.protocol
        self.assertIsNotNone(old)
        self.link.ready=True;self.link.auto_at=9;self.link.pending_ack=b'ack'
        i.recv.side_effect=ConnectionResetError(errno.ECONNRESET,'connection reset by peer')
        self.service(2)
        c.close.assert_called_once();i.close.assert_called_once()
        self.assertFalse(self.link.connections)
        self.assertIsNone(self.link.protocol);self.assertIsNone(self.link.pending_ack)
        self.assertIsNone(self.link.peer);self.assertFalse(self.link.ready)
        self.assertIn('waiting for reconnection',self.report.call_args.args[1])
        self.channels(3);self.service(3)
        self.assertIsNot(old,self.link.protocol)
        self.assertEqual(len(self.link.connections),2)
    def test_home_chord_staggered_release(self):
        c,i=self.channels()
        cmd=bytearray(50);cmd[0]=0xa2;cmd[1]=1;cmd[11]=2
        i.recv.side_effect=[bytes(cmd)]+[BlockingIOError()]*10
        for t,pressed,expected in [(1,set(),0),(2,{310,311},16),(3,{311},0),(4,set(),0),(5,{311},1),(6,{310,311},16),(7,{310},0),(8,set(),0),(9,{310},2)]:
            self.link.service(t,self.address,pressed,{},self.mapping,True,self.log,self.report)
            self.assertEqual(i.send.call_args.args[0][4:7],bytes([0,expected,0]))
        self.link.reset()
        self.assertFalse(self.link.home_latched)
    def test_eof_control(self):
        c,i=self.channels();c.recv.side_effect=None;c.recv.return_value=b''
        self.service()
        self.assertFalse(self.link.connections)
    def test_eof_interrupt(self):
        c,i=self.channels();i.recv.side_effect=None;i.recv.return_value=b''
        self.service()
        self.assertFalse(self.link.connections)
    def test_send_broken_pipe(self):
        c,i=self.channels();i.send.side_effect=BrokenPipeError(errno.EPIPE,'closed')
        self.service()
        self.assertFalse(self.link.connections)
    def test_unrelated_error_not_swallowed(self):
        c,i=self.channels();i.recv.side_effect=OSError(errno.EINVAL,'invalid')
        with self.assertRaises(OSError):self.service()
        self.link.reset()
    def test_half_channel_timeout(self):
        c=Mock();self.link.add(17,c,self.peer,1)
        self.service(10);self.assertTrue(self.link.connections)
        self.service(11);self.assertFalse(self.link.connections);c.close.assert_called_once()
    def test_different_peer(self):
        self.link.add(17,Mock(),self.peer,1)
        with self.assertRaises(ValueError):self.link.add(19,Mock(),'OTHER',1)
        self.link.reset()
    def test_hci_reason(self):
        event=bytes.fromhex('050400010013')
        self.assertIn('remote termination',s.base.summarize_hci(struct.pack('<HHH',3,0,len(event))+event))
    def test_real_socketpair_disconnect(self):
        c,remote_c=socket.socketpair(type=socket.SOCK_SEQPACKET)
        i,remote_i=socket.socketpair(type=socket.SOCK_SEQPACKET)
        try:
            c.setblocking(False);i.setblocking(False)
            self.link.add(17,c,self.peer,1);self.link.add(19,i,self.peer,1)
            self.service()
            self.assertTrue(remote_i.recv(1024).startswith(b'\xa1'))
            remote_i.close()
            self.service(2);self.assertFalse(self.link.connections)
        finally:
            self.link.reset();remote_c.close();remote_i.close()
